"""Card, hero and details text match the Android TV app without Kodi installed."""

import unittest

from resources.lib.silo import present


def image(item, kind):
    value = item.get(kind + "_url")
    return "https://example.invalid/" + value if value else ""


EPISODE = {
    "content_id": "episode-1", "type": "episode", "title": "The Return", "series_title": "Example Show",
    "season_number": "2", "episode_number": "8", "runtime": "52", "content_rating": "TV-MA",
    "position_seconds": 1990.0, "duration_seconds": 3108, "backdrop_url": "still.jpg", "poster_url": "poster.jpg",
    "logo_url": "logo.png", "overview": "Something happens.",
    "overlay_summary": {"resolution": "2160p", "hdr": "DV HDR10", "audio": "Atmos"},
}
MOVIE = {
    "content_id": "movie-1", "type": "movie", "title": "Example Movie", "year": 2024, "runtime": 133,
    "rating_imdb": 7.84, "genres": ["Drama", "Thriller"], "content_rating": "PG-13",
    "overlay_summary": {"resolution": "1080p", "hdr": "SDR", "audio": "EAC3"},
    "user_state": {"played": True}, "poster_url": "poster.jpg",
}


class CardTests(unittest.TestCase):
    def test_wide_episode_card_shows_series_episode_badge_and_progress(self):
        card = present.card(EPISODE, image, wide=True)
        self.assertEqual(card["label"], "Example Show")
        self.assertEqual(card["label2"], "The Return")
        self.assertEqual(card["badge"], "S2 · E8")
        self.assertEqual(card["progress"], 64)
        self.assertFalse(card["watched"])
        self.assertEqual(card["art"]["thumb"], "https://example.invalid/still.jpg")

    def test_poster_cards_show_year_and_episode_code(self):
        self.assertEqual(present.card(MOVIE, image)["label2"], "2024")
        self.assertTrue(present.card(MOVIE, image)["watched"])
        self.assertEqual(present.card(EPISODE, image)["label2"], "S2:E8 · The Return")

    def test_missing_or_invalid_progress_hides_the_bar(self):
        for item in ({}, {"position_seconds": "x", "duration_seconds": 10},
                     {"position_seconds": 5, "duration_seconds": 0}, {"position_seconds": True, "runtime": 10}):
            self.assertEqual(present.progress_percent(item), 0, item)
        self.assertEqual(present.progress_percent({"user_data": {"position_seconds": 300}, "runtime": 10}), 50)

    def test_video_items_drop_books_and_malformed_entries(self):
        items = [MOVIE, {"type": "audiobook", "content_id": "a"}, {"type": "movie"}, "x", None]
        self.assertEqual(present.video_items(items), [MOVIE])


class HeroTests(unittest.TestCase):
    def test_badges_follow_android_order(self):
        self.assertEqual(present.badges(EPISODE), ["4K", "DOLBY VISION", "ATMOS", "TV-MA"])
        self.assertEqual(present.badges(MOVIE), ["FHD", "EAC3", "PG-13"])
        version = {"resolution": "2160p", "hdr": True, "codec_audio": "truehd"}
        self.assertEqual(present.badges({}, version), ["4K", "HDR", "TRUEHD"])

    def test_version_badges_match_the_home_card_for_the_same_file(self):
        # Issue #3: Home showed 4K · Dolby Vision · DTS-HD, details 4K · HDR · DTS.
        item = {"overlay_summary": {"resolution": "2160p", "hdr": "DV HDR10", "audio": "DTS-HD"}}
        version = {"resolution": "2160p", "hdr": True, "codec_audio": "dts",
                   "video_tracks": [{"codec": "hevc", "video_range_type": "DOVIWithHDR10",
                                     "dolby_vision": "Profile 8", "dv_profile": 8}],
                   "audio_tracks": [{"codec": "dts", "profile": "DTS-HD MA", "title": "DTS-HD MA 5.1", "default": True},
                                    {"codec": "flac", "title": "FLAC 2.0", "default": False}]}
        self.assertEqual(present.badges(item, version), present.badges(item))
        self.assertEqual(present.badges(item, version), ["4K", "DOLBY VISION", "DTS-HD"])

    def test_version_dolby_vision_is_read_from_any_of_its_track_fields(self):
        for track in ({"dolby_vision": "Profile 5"}, {"dv_profile": 7}, {"video_range_type": "DOVI"}):
            with self.subTest(track=track):
                version = {"resolution": "2160p", "hdr": False, "video_tracks": [track]}
                self.assertEqual(present.badges({}, version), ["4K", "DOLBY VISION"])

    def test_version_hdr_is_read_from_its_tracks_when_the_file_flag_is_off(self):
        for track in ({"video_range_type": "HDR10"}, {"video_range_type": "HDR10Plus"}, {"hdr10_plus": True},
                      {"video_range_type": "HLG"}, {"color_transfer": "smpte2084"}, {"color_transfer": "arib-std-b67"}):
            with self.subTest(track=track):
                version = {"resolution": "2160p", "hdr": False, "video_tracks": [track]}
                self.assertEqual(present.badges({}, version), ["4K", "HDR"])
        sdr = {"resolution": "1080p", "hdr": False, "video_tracks": [{"video_range_type": "SDR", "color_transfer": "bt709"}]}
        self.assertEqual(present.badges({}, sdr), ["FHD"])

    def test_version_audio_names_the_default_track_like_the_server(self):
        def version(*tracks, codec="dts"):
            return {"resolution": "1080p", "codec_audio": codec, "audio_tracks": list(tracks)}
        atmos = {"codec": "truehd", "profile": "Dolby TrueHD + Dolby Atmos", "title": "TrueHD 7.1", "default": True}
        self.assertEqual(present.badges({}, version(atmos, codec="truehd")), ["FHD", "ATMOS"])
        dtsx = {"codec": "dts", "embedded_title": "DTS:X 7.1", "default": True}
        self.assertEqual(present.badges({}, version(dtsx)), ["FHD", "DTS-HD"])
        # The default track wins over a better track that is not the default.
        plain = {"codec": "dts", "title": "DTS 5.1", "default": True}
        lossless = {"codec": "truehd", "title": "TrueHD 7.1", "default": False}
        self.assertEqual(present.badges({}, version(plain, lossless)), ["FHD", "DTS"])
        # With no default track, the first track that names a format is used.
        self.assertEqual(present.badges({}, version({"codec": "eac3", "default": False}, codec="eac3")), ["FHD", "EAC3"])

    def test_version_audio_falls_back_to_the_file_codec(self):
        self.assertEqual(present.badges({}, {"resolution": "720p", "codec_audio": "ac3"}), ["HD", "AC3"])
        self.assertEqual(present.badges({}, {"resolution": "720p", "codec_audio": "opus"}), ["HD", "OPUS"])

    def test_resolution_badges_tell_each_tier_apart(self):
        # Silo labels files 480p, 720p, 1080p, 2160p or 4320p.
        for value, badge in (("4320p", "8K"), ("2160p", "4K"), ("4K", "4K"), ("uhd", "4K"), ("1080p", "FHD"),
                             ("1080i", "FHD"), ("720p", "HD"), ("576p", "SD"), ("480p", "SD"), ("480i", "SD"),
                             ("sd", "SD"), ("", ""), (None, ""), ("unknown", "")):
            self.assertEqual(present.resolution_badge(value), badge, value)

    def test_hero_meta_for_episode_and_movie(self):
        self.assertEqual(present.hero_meta(EPISODE), "S2 E8 · The Return · 52 min · 19m left")
        self.assertEqual(present.hero_meta(MOVIE), "2024 · 2h 13m · IMDb 7.8 · Drama")

    def test_hero_respects_plot_setting(self):
        hero = present.hero(EPISODE, image, show_plot=False)
        self.assertEqual(hero["synopsis"], "")
        self.assertEqual(hero["logo"], "https://example.invalid/logo.png")
        self.assertEqual(hero["title"], "Example Show")

    def test_badge_width_grows_with_text(self):
        self.assertLess(present.badge_width("HD"), present.badge_width("DOLBY VISION"))

    def test_a_collection_card_has_its_own_hero(self):
        card = {"id": "k1", "type": present.COLLECTION, "title": "Example Franchise", "count": 12,
                "overview": "Every film.", "backdrop_url": "https://example.invalid/wide.jpg"}
        hero = present.hero(card, lambda item, kind: item.get(kind + "_url", ""))
        self.assertEqual(hero, {"backdrop": "https://example.invalid/wide.jpg", "logo": "", "title": "Example Franchise",
                                "badges": [], "meta": "12 titles", "synopsis": "Every film."})
        self.assertEqual(present.hero(dict(card, title=""), lambda item, kind: "", show_plot=False),
                         {"backdrop": "", "logo": "", "title": "Collection", "badges": [], "meta": "12 titles",
                          "synopsis": ""})

    def test_count_text(self):
        self.assertEqual([present.count_text(value) for value in (0, 1, 2, 1234, None, True, -1, "3")],
                         ["0 titles", "1 title", "2 titles", "1,234 titles", "", "", "", ""])


class DetailsTests(unittest.TestCase):
    def test_detail_meta_per_type(self):
        self.assertEqual(present.detail_meta(MOVIE), "2024 · 2h 13m · IMDb 7.8 · Drama · Thriller")
        series = {"type": "series", "year": 2022, "season_count": 2, "rating_tmdb": 8.4}
        self.assertEqual(present.detail_meta(series), "2022 · 2 Seasons · TMDb 8.4")
        episode = dict(EPISODE, air_date="2026-03-30T00:00:00Z")
        self.assertEqual(present.detail_meta(episode), "S2 · E8 · 2026-03-30 · 52 min")

    def test_credit_line_prefers_director_then_creator_then_cast(self):
        crew = [{"job": "Producer", "name": "A"}, {"job": "Director", "name": "B"}]
        self.assertEqual(present.credit_line({"crew": crew}), "Directed by B")
        self.assertEqual(present.credit_line({"crew": [{"job": "Creator", "name": "C"}]}), "Created by C")
        cast = [{"name": "D"}, {"name": "E"}, {"name": "F"}, {"name": "G"}]
        self.assertEqual(present.credit_line({"cast": cast}), "Starring D, E, F")
        self.assertEqual(present.credit_line({}), "")

    def test_seasons_put_specials_last_and_start_at_next_up(self):
        seasons = [{"content_id": "s0", "season_number": 0, "is_specials": True},
                   {"content_id": "s2", "season_number": 2, "title": "Season 2"},
                   {"content_id": "s1", "season_number": 1}]
        ordered = present.ordered_seasons(seasons)
        self.assertEqual([season["content_id"] for season in ordered], ["s1", "s2", "s0"])
        self.assertEqual([present.season_label(season) for season in ordered], ["Season 1", "Season 2", "Specials"])
        self.assertEqual(present.initial_season_index({"play_season_number": 2}, ordered), 1)
        self.assertEqual(present.initial_season_index({}, ordered), 0)

    def test_episode_caption(self):
        line1, line2 = present.episode_caption({"season_number": 1, "episode_number": 2, "title": "Pilot",
                                                "air_date": "2022-02-18", "runtime": 57})
        self.assertEqual(line1, "S01E02 · Pilot")
        self.assertEqual(line2, "2022-02-18 · 57 min")


class ProfileTests(unittest.TestCase):
    def test_initials(self):
        self.assertEqual(present.initials("Example Person"), "EP")
        self.assertEqual(present.initials("kid"), "K")
        self.assertEqual(present.initials(""), "?")

    def test_avatar_urls_become_png_and_unsafe_urls_are_dropped(self):
        self.assertEqual(present.avatar_image("https://avatars.example.invalid/9.x/robot/svg?seed=a"),
                         "https://avatars.example.invalid/9.x/robot/png?seed=a")
        self.assertEqual(present.avatar_image("https://example.invalid/a.png"), "https://example.invalid/a.png")
        for url in ("", None, "https://example.invalid/a.svg", "file:///etc/passwd",
                    "https://user:pass@example.invalid/a.png"):
            self.assertEqual(present.avatar_image(url), "", url)


if __name__ == "__main__":
    unittest.main()
