"""The playback session's control socket: admin messages, pause, resume and stop."""

import json
import queue
import time
import unittest

from resources.lib.silo import control_lane, wsclient

# The class control_lane catches: other test modules import the api module again under their stubs.
ApiError = control_lane.ApiError

SESSION = "session/opaque id"


class FakeSocket:
    def __init__(self, *incoming):
        self.incoming = queue.Queue()
        for item in incoming:
            self.incoming.put(item)
        self.sent, self.closed = [], False

    def recv(self):
        item = self.incoming.get(timeout=5)
        if isinstance(item, Exception):
            raise item
        return item if isinstance(item, str) else json.dumps(item)

    def send_text(self, text):
        if self.closed:
            raise wsclient.Closed(1000, "closed")
        self.sent.append(json.loads(text))

    def close(self, code=1000, reason=""):
        self.closed = True
        self.incoming.put(wsclient.Closed(code, reason))


class FakeClient:
    server_url = "https://silo.example/media"

    def __init__(self, tickets=None):
        self.tickets = list(tickets or [])
        self.calls = []

    def request(self, method, path, body=None):
        self.calls.append((method, path, body))
        answer = self.tickets.pop(0) if self.tickets else {"ticket": "t-more"}
        if isinstance(answer, Exception):
            raise answer
        return answer


def wait_for(condition, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return False


def command(name, payload=None, command_id="c1", admin=True, session_id=SESSION):
    frame = {"type": "command", "command_id": command_id, "session_id": session_id, "name": name,
             "payload": payload or {}}
    if admin:
        frame["issued_by"] = {"kind": "admin"}
    return frame


class DecideTests(unittest.TestCase):
    def test_an_admin_message_is_shown_with_its_title(self):
        decided = control_lane.decide(command("display_message", {"title": "Maintenance", "message": " Back at 9 "}))
        self.assertEqual(decided, ("completed", None, ("message", "Maintenance", "Back at 9")))

    def test_a_message_without_text_is_refused(self):
        self.assertEqual(control_lane.decide(command("display_message", {"title": "Only a title"})),
                         ("rejected", "missing_message", None))

    def test_a_server_restart_shows_the_admins_words_or_the_default(self):
        self.assertEqual(control_lane.decide(command("server_restarting", {"title": "", "message": ""})),
                         ("completed", None, ("message", "Server restarting",
                                              "Playback may end shortly while the server restarts.")))
        self.assertEqual(control_lane.decide(command("server_restarting", {"title": "Update", "message": "Two minutes"})),
                         ("completed", None, ("message", "Update", "Two minutes")))

    def test_pause_and_resume_are_taken_except_in_a_watch_party(self):
        self.assertEqual(control_lane.decide(command("pause")), ("completed", None, ("pause",)))
        self.assertEqual(control_lane.decide(command("unpause")), ("completed", None, ("unpause",)))
        # The room owns pause and play for everyone in it.
        self.assertEqual(control_lane.decide(command("pause"), party=True), ("rejected", "watch_party", None))
        self.assertEqual(control_lane.decide(command("unpause"), party=True), ("rejected", "watch_party", None))

    def test_an_admin_stop_says_why_playback_ended(self):
        self.assertEqual(control_lane.decide(command("stop")),
                         ("completed", None, ("stop", "An administrator stopped this playback session.")))
        self.assertEqual(control_lane.decide(command("terminate")),
                         ("completed", None, ("stop", "An administrator ended this playback session.")))
        self.assertEqual(control_lane.decide(command("stop", {"message": "Closing for the night"})),
                         ("completed", None, ("stop", "Closing for the night")))
        # Only an administrator's stop explains itself.
        self.assertEqual(control_lane.decide(command("stop", admin=False)), ("completed", None, ("stop", None)))
        self.assertEqual(control_lane.decide(command("stop"), party=True)[0], "completed")

    def test_commands_this_player_does_not_take_are_refused(self):
        for name in ("seek", "set_volume", "play_media", "play_pause", "set_audio_track",
                     "set_subtitle_track", "plan_invalidated", "something_new"):
            self.assertEqual(control_lane.decide(command(name, {"position_seconds": 3})),
                             ("rejected", "unsupported_command", None), name)
        self.assertEqual(control_lane.decide(command("server_shutting_down")), ("completed", None, None))


class LaneTests(unittest.TestCase):
    def open(self, *sockets, tickets=None, party=False):
        self.client = FakeClient(tickets or [{"ticket": "t1"}, {"ticket": "t2"}, {"ticket": "t3"}])
        self.sockets = list(sockets)
        self.connects, self.events, self.waits = [], [], []

        def connect(url, protocols, **kwargs):
            self.connects.append((url, protocols))
            if not self.sockets:
                raise wsclient.HandshakeError("no more sockets", 404)
            answer = self.sockets.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        def wait(seconds):
            self.waits.append(seconds)
            time.sleep(0.01)
            return False

        lane = control_lane.start(self.client, SESSION, "install-1", "1.1.1", party=party,
                                  log=self.events.append, connect=connect, backoff=(0.01, 0.01), wait=wait)
        self.addCleanup(lane.close)
        return lane

    def test_the_lane_says_hello_and_answers_each_command_before_the_player_applies_it(self):
        sock = FakeSocket(command("display_message", {"title": "", "message": "Hello"}, "c1"),
                          command("pause", None, "c2"), command("seek", {"position_seconds": 9}, "c3"))
        lane = self.open(sock)
        self.assertTrue(wait_for(lambda: len(sock.sent) >= 7))
        self.assertEqual(self.client.calls, [("POST", "/playback/sessions/session%2Fopaque%20id/control/ws-ticket",
                                              {"installation_id": "install-1"})])
        self.assertEqual(self.connects[0], (
            "wss://silo.example/media/api/v2/playback/sessions/session%2Fopaque%20id/control/ws",
            ["silo.playback-control.v2", "silo.ticket.t1"]))
        hello = sock.sent[0]
        self.assertEqual(hello["type"], "hello")
        self.assertEqual(hello["session_id"], SESSION)
        self.assertEqual(hello["client"], {"name": "Founders Theater", "version": "1.1.1"})
        self.assertEqual(set(hello["capabilities"]["commands"]),
                         {"pause", "unpause", "stop", "terminate", "display_message",
                          "server_restarting", "server_shutting_down"})
        answers = [(frame["type"], frame["command_id"], frame.get("status")) for frame in sock.sent[1:7]]
        self.assertEqual(answers, [("ack", "c1", "accepted"), ("result", "c1", "completed"),
                                   ("ack", "c2", "accepted"), ("result", "c2", "completed"),
                                   ("ack", "c3", "accepted"), ("result", "c3", "rejected")])
        self.assertTrue(all(frame["session_id"] == SESSION for frame in sock.sent))
        self.assertEqual(sock.sent[6]["error"], "unsupported_command")
        self.assertEqual(lane.take(), [("message", "", "Hello"), ("pause",)])
        self.assertEqual(lane.take(), [])
        self.assertIn("control_connected", self.events)

    def test_a_watch_party_lane_refuses_pause(self):
        sock = FakeSocket(command("pause"))
        lane = self.open(sock, party=True)
        self.assertTrue(wait_for(lambda: len(sock.sent) >= 3))
        self.assertEqual((sock.sent[2]["status"], sock.sent[2]["error"]), ("rejected", "watch_party"))
        self.assertEqual(lane.take(), [])

    def test_frames_that_are_not_commands_for_this_session_are_left_unanswered(self):
        sock = FakeSocket("not json", {"type": "event", "name": "markers_updated"}, ["a list"],
                          command("pause", command_id=""), command("pause", command_id="other", session_id="another"),
                          command("display_message", {"message": "Last"}, "c9"))
        lane = self.open(sock)
        self.assertTrue(wait_for(lambda: len(sock.sent) >= 3))
        time.sleep(0.05)
        self.assertEqual([frame.get("command_id") for frame in sock.sent[1:]], ["c9", "c9"])
        self.assertEqual(lane.take(), [("message", "", "Last")])

    def test_the_lane_reconnects_with_a_fresh_ticket_after_the_socket_drops(self):
        first = FakeSocket(wsclient.Closed(1006, ""))
        second = FakeSocket(command("display_message", {"message": "Again"}, "c2"))
        lane = self.open(first, second)
        self.assertTrue(wait_for(lambda: len(second.sent) >= 3))
        self.assertEqual([protocols[1] for _url, protocols in self.connects], ["silo.ticket.t1", "silo.ticket.t2"])
        self.assertEqual(second.sent[0]["type"], "hello")
        self.assertEqual(lane.take(), [("message", "", "Again")])
        self.assertIn("control_socket_closed_1006", self.events)

    def test_network_trouble_minting_a_ticket_is_retried(self):
        sock = FakeSocket()
        self.open(sock, tickets=[OSError("timed out"), ApiError(502, "Bad gateway"), {"ticket": "t3"}])
        self.assertTrue(wait_for(lambda: len(sock.sent) >= 1))
        self.assertEqual(self.connects[0][1][1], "silo.ticket.t3")

    def test_a_session_the_server_is_still_rebuilding_is_asked_again_after_its_wait(self):
        # After a server restart the mint answers 503 until Kodi's next media request
        # rebuilds the session; it says how long to wait.
        sock = FakeSocket()
        lane = self.open(sock, tickets=[ApiError(503, "Not active yet", "dependency_unavailable",
                                                 {"Retry-After": "5"}),
                                        ApiError(503, "Unavailable", "dependency_unavailable",
                                                 {"retry-after": "600"}),
                                        {"ticket": "t3"}])
        self.assertTrue(wait_for(lambda: sock.sent))
        self.assertIsNone(lane.ended)
        self.assertEqual(self.connects[0][1][1], "silo.ticket.t3")
        self.assertEqual(self.waits[:2], [5.0, 60.0])  # Never sooner than asked, at most a minute.

    def test_a_refused_upgrade_asks_for_a_new_ticket(self):
        # 401 at the upgrade: the ticket was spent or could not be read; 503: the
        # server could not check the sign-in. Neither is the session ending.
        sock = FakeSocket()
        lane = self.open(wsclient.HandshakeError("expired", 401), wsclient.HandshakeError("busy", 503), sock)
        self.assertTrue(wait_for(lambda: sock.sent))
        self.assertIsNone(lane.ended)
        self.assertEqual([protocols[1] for _url, protocols in self.connects],
                         ["silo.ticket.t1", "silo.ticket.t2", "silo.ticket.t3"])

    def test_the_lane_gives_up_when_the_session_is_gone_or_not_this_profiles(self):
        for status in (401, 403, 404, 410):
            with self.subTest(status=status):
                lane = self.open(tickets=[ApiError(status, "No")])
                self.assertTrue(wait_for(lambda: lane.ended is not None))
                self.assertEqual(self.connects, [])
                self.assertEqual(len(self.client.calls), 1)
                self.assertEqual(lane.ended, "gave_up_{}".format(status))

    def test_a_refused_upgrade_for_an_ended_session_is_final(self):
        lane = self.open(wsclient.HandshakeError("gone", 404))
        self.assertTrue(wait_for(lambda: lane.ended is not None))
        self.assertEqual(lane.ended, "gave_up_404")
        self.assertEqual(len(self.connects), 1)

    def test_close_ends_the_socket_and_the_thread(self):
        sock = FakeSocket()
        lane = self.open(sock)
        self.assertTrue(wait_for(lambda: sock.sent))
        lane.close()
        self.assertTrue(sock.closed)
        self.assertTrue(wait_for(lambda: not lane.alive()))
        self.assertEqual(len(self.connects), 1)


class SocketUrlTests(unittest.TestCase):
    def test_the_socket_follows_the_servers_scheme_and_path(self):
        self.assertEqual(control_lane.socket_url("http://silo.example:8096", "s1"),
                         "ws://silo.example:8096/api/v2/playback/sessions/s1/control/ws")
        self.assertEqual(control_lane.socket_url("https://silo.example/media/", "a b"),
                         "wss://silo.example/media/api/v2/playback/sessions/a%20b/control/ws")


if __name__ == "__main__":
    unittest.main()
