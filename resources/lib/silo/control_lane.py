"""The playback session's control socket: what the Silo server's admin sends this player.

While a title plays, a background thread mints a single-use ticket (POST
/playback/sessions/{id}/control/ws-ticket), opens .../control/ws offering
silo.playback-control.v2 and the ticket, says hello and reads commands. The server
sends an administrator's display_message, pause, unpause, stop and terminate, and
server_restarting before a restart; this player refuses anything else.

Each command is acknowledged and answered as it arrives, before the player applies it,
as the Silo apps do: a pause or stop left unanswered past its deadline (three seconds
by default) ends the session, and the player loop can be busy for longer than that.
The loop takes the actions with ``take()``; nothing here touches Kodi. In a Watch
Party the room owns pause and play, so those are refused there.

A dropped socket reconnects with a fresh ticket. A session that has ended or is not
this profile's, a sign-in that is gone, or a server without the control socket ends
the lane. After a server restart the ticket answers 503 until Kodi's next media request
rebuilds the session, so a 503 is asked again, never sooner than its Retry-After. Silo's
docs/realtime-api.md and docs/architecture/playback-protocol-v3.md describe the protocol.
"""

import json
import threading
import time
from urllib.parse import quote, urlsplit, urlunsplit

from . import wsclient
from .api import ApiError

PROTOCOL = "silo.playback-control.v2"
TICKET_PREFIX = "silo.ticket."
CLIENT_NAME = "Founders Theater"
# The commands this player takes; hello names them.
COMMANDS = ("display_message", "pause", "unpause", "stop", "terminate", "server_restarting", "server_shutting_down")
# The Silo apps' wording.
STOPPED_NOTICE = "An administrator stopped this playback session."
ENDED_NOTICE = "An administrator ended this playback session."
RESTART_TITLE = "Server restarting"
RESTART_MESSAGE = "Playback may end shortly while the server restarts."
# Answers that asking again will not change: signed out (the client already refreshed
# once), not this profile's session, the session ended, or a server without the
# control socket. 503 (not rebuilt here yet, or the sign-in could not be checked) and
# 409 are asked again.
MINT_FINAL = frozenset({400, 401, 403, 404, 405, 410, 422, 501})
# At the upgrade a 401 means the ticket was spent or could not be read: mint another.
UPGRADE_FINAL = MINT_FINAL - {401}
MAX_RETRY_AFTER = 60.0
HEALTHY_SECONDS = 30.0


def _session_path(session_id):
    return "/playback/sessions/" + quote(str(session_id), safe="") + "/control"


def ticket(client, session_id, installation_id):
    """A single-use socket ticket (at most 30 seconds) for this profile's own session."""
    body = {"installation_id": installation_id} if installation_id else {}
    response = client.request("POST", _session_path(session_id) + "/ws-ticket", body)
    return str((response if isinstance(response, dict) else {}).get("ticket") or "")


def socket_url(server_url, session_id):
    """wss:// (ws:// for http) of the session's control socket, keeping a path prefix."""
    parts = urlsplit(server_url)
    scheme = "wss" if parts.scheme == "https" else "ws"
    path = parts.path.rstrip("/") + "/api/v2" + _session_path(session_id) + "/ws"
    return urlunsplit((scheme, parts.netloc, path, "", ""))


def _retry_after(headers):
    """Seconds a refusal asks to wait (Retry-After), at most a minute; 0 without one."""
    value = next((value for key, value in (headers or {}).items() if str(key).lower() == "retry-after"), None)
    try:
        seconds = float(str(value).strip())
    except (TypeError, ValueError):
        return 0.0
    return min(max(seconds, 0.0), MAX_RETRY_AFTER)


def _text(payload, key):
    value = payload.get(key)
    return value.strip() if isinstance(value, str) else ""


def decide(frame, party=False):
    """(status, error, action) for one command: the result to send, and what the player
    does, or None. Actions: ("message", title, text), ("pause",), ("unpause",) and
    ("stop", notice), where notice is None unless an administrator stopped it."""
    name = frame.get("name")
    payload = frame.get("payload") if isinstance(frame.get("payload"), dict) else {}
    if name == "display_message":
        text = _text(payload, "message")
        if not text:
            return "rejected", "missing_message", None
        return "completed", None, ("message", _text(payload, "title"), text)
    if name == "server_restarting":
        return "completed", None, ("message", _text(payload, "title") or RESTART_TITLE,
                                   _text(payload, "message") or RESTART_MESSAGE)
    if name == "server_shutting_down":
        return "completed", None, None  # Taken and left alone, as Android does; the server never sends it.
    if name in ("pause", "unpause"):
        if party:
            return "rejected", "watch_party", None
        return "completed", None, (name,)
    if name in ("stop", "terminate"):
        issued = frame.get("issued_by")
        notice = None
        if isinstance(issued, dict) and str(issued.get("kind") or "").strip().lower() == "admin":
            notice = _text(payload, "message") or (STOPPED_NOTICE if name == "stop" else ENDED_NOTICE)
        return "completed", None, ("stop", notice)
    return "rejected", "unsupported_command", None


def start(client, session_id, installation_id, version, party=False, log=None, connect=wsclient.connect,
          backoff=(2.0, 4.0, 8.0, 16.0, 30.0), wait=None):
    """Open the lane for one playback session; ``close()`` it when playback ends."""
    return ControlLane(client, session_id, installation_id, version, party=party, log=log, connect=connect,
                       backoff=backoff, wait=wait).start()


class ControlLane:
    def __init__(self, client, session_id, installation_id, version, party=False, log=None,
                 connect=wsclient.connect, backoff=(2.0, 4.0, 8.0, 16.0, 30.0), mono=time.monotonic, wait=None):
        self.client = client
        self.session_id = str(session_id)
        self.installation_id = installation_id
        self.version = str(version or "") or "0"  # The server ignores a hello without one.
        self.party = bool(party)
        self.connect = connect
        self.backoff = tuple(backoff)
        self.log = log or (lambda event: None)
        self.mono = mono
        self.ended = None  # Why the lane stopped trying, once it has.
        self._lock = threading.Lock()
        self._actions = []
        self._socket = None
        self._stop = threading.Event()
        # wait(seconds) sleeps between attempts and returns True once the lane is closed.
        self.wait = wait or self._stop.wait
        self._thread = None

    def start(self):
        self._thread = threading.Thread(target=self._run, name="silo-playback-control", daemon=True)
        self._thread.start()
        return self

    def alive(self):
        return self._thread is not None and self._thread.is_alive()

    def take(self):
        """The actions that arrived since the last call, oldest first."""
        with self._lock:
            actions, self._actions = self._actions, []
        return actions

    def close(self):
        self._stop.set()
        with self._lock:
            sock, self._socket = self._socket, None
        if sock is not None:
            try:
                sock.close(1000)
            except wsclient.WebSocketError:
                pass

    def _send(self, sock, frame):
        sock.send_text(json.dumps(frame, separators=(",", ":")))

    def _give_up(self, status):
        self.ended = "gave_up_{}".format(status)
        self.log("control_" + self.ended)

    def _run(self):
        failures = 0
        while not self._stop.is_set():
            sock, opened_at, asked = None, None, 0.0
            try:
                value = ticket(self.client, self.session_id, self.installation_id)
                if not value:
                    raise ValueError("The server returned no ticket.")
                if self._stop.is_set():
                    return
                sock = self.connect(socket_url(self.client.server_url, self.session_id),
                                    [PROTOCOL, TICKET_PREFIX + value])
                with self._lock:
                    closed = self._stop.is_set()
                    if not closed:
                        self._socket = sock
                if closed:
                    sock.close(1000)
                    return
                opened_at = self.mono()
                self._send(sock, {"type": "hello", "session_id": self.session_id,
                                  "client": {"name": CLIENT_NAME, "version": self.version},
                                  "capabilities": {"commands": list(COMMANDS)}})
                self.log("control_connected")
                while not self._stop.is_set():
                    self._handle(sock, sock.recv())
            except ApiError as error:
                if error.status in MINT_FINAL:
                    self._give_up(error.status)
                    return
                asked = _retry_after(error.headers)
                self.log("control_ticket_failed")
            except wsclient.HandshakeError as error:
                if error.status in UPGRADE_FINAL:
                    self._give_up(error.status)
                    return
                self.log("control_connect_failed")
            except wsclient.Closed as closed:
                if not self._stop.is_set():
                    self.log("control_socket_closed_{}".format(closed.code))
            except (wsclient.WebSocketError, OSError, ValueError):
                self.log("control_connect_failed")
            finally:
                with self._lock:
                    if self._socket is sock:
                        self._socket = None
            if self._stop.is_set():
                return
            if opened_at is not None and self.mono() - opened_at >= HEALTHY_SECONDS:
                failures = 0
            failures += 1
            if self.wait(max(self.backoff[min(failures - 1, len(self.backoff) - 1)], asked)):
                return

    def _handle(self, sock, text):
        try:
            frame = json.loads(text)
        except ValueError:
            return
        if not isinstance(frame, dict) or frame.get("type") != "command":
            return  # Events (markers, subtitles) have no use here yet.
        command_id = frame.get("command_id")
        if not isinstance(command_id, str) or not command_id or frame.get("session_id") != self.session_id:
            return
        self._send(sock, {"type": "ack", "command_id": command_id, "session_id": self.session_id,
                          "status": "accepted"})
        status, error, action = decide(frame, self.party)
        result = {"type": "result", "command_id": command_id, "session_id": self.session_id, "status": status}
        if error:
            result["error"] = error
        self._send(sock, result)
        name = "".join(char for char in str(frame.get("name")) if char.isalnum() or char == "_")[:32]
        self.log("control_{}_{}".format(name or "command", status))
        if action is not None:
            with self._lock:
                self._actions.append(action)
