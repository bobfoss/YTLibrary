from __future__ import annotations

import json
import io
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from yt_library import cli
from yt_library.config import (
    CONFIG_NORMALIZERS,
    ConfigStore,
    DEFAULT_CONFIG,
    configured_admin_advanced,
    configured_archivarix_auto_retry,
    configured_archivarix_max_in_flight,
    configured_archivarix_request_timeout,
    configured_archivarix_retry_attempts,
    configured_archivarix_retry_backoff,
    configured_archivarix_stream_timeout,
    configured_channel_history_card_layout,
    configured_channel_playlisted_video_card_layout,
    configured_channel_playlist_card_layout,
    configured_dispatch_mode,
    configured_display_timezone,
    configured_filter_preferences,
    configured_hide_empty_filters,
    configured_history_card_layout,
    configured_job_dispatch_delay,
    configured_navigation_group_tree_collapsed,
    configured_page_size,
    configured_partial_completion_min_percent,
    configured_playlist_card_layout,
    configured_plugins,
    configured_proxy,
    configured_proxy_address,
    configured_request_delay_range,
    configured_search_card_layout,
    configured_search_filter_tree_expanded,
    configured_sort_preferences,
    configured_update_frequency,
    configured_update_hour_minute,
    configured_update_time,
    configured_use_proxy,
    configured_week_start,
    configured_youtube_max_in_flight,
    effective_display_timezone,
    ensure_config_file,
    ensure_directory,
    load_config,
    next_update_at,
    normalize_config,
    save_config,
    valid_update_frequency,
    valid_filter_preference_key,
    valid_navigation_group_tree_node,
    valid_search_filter_tree_node,
    valid_update_hour_minute,
    valid_update_time,
)


class ConfigTests(unittest.TestCase):
    def test_invalid_preferences_and_legacy_intervals_do_not_pollute_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "config.json"
            path.write_text("[]", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "JSON object"):
                load_config(path)
            raw = {
                "plugins": {"test": True}, "update_daily": "yes", "update_hour_minute": "bad",
                "use_proxy": "on", "proxy": "socks5h://example.invalid:80", "page_size": "bad",
                "plugin_page_preferences": [], "search_filter_tree_expanded": "bad",
                "navigation_group_tree_collapsed": "bad",
            }
            for prefix in ("youtube", "archivarix"):
                for key in ("interval", "delay_min", "delay_max"):
                    raw[f"{prefix}_request_{key}_seconds"] = "bad" if prefix == "youtube" else "NaN"
            path.write_text(json.dumps(raw), encoding="utf-8")
            settings = load_config(path)
            self.assertTrue(settings["use_proxy"])
            self.assertFalse(valid_update_hour_minute("bad"))
            self.assertEqual(settings["update_frequency"], "daily")
            self.assertEqual(settings["plugins"], {"test": {"enabled": True}})
            for key in (
                "page_size", "plugin_page_preferences", "search_filter_tree_expanded",
                "navigation_group_tree_collapsed", "update_hour_minute", "job_dispatch_delay_seconds",
                "request_delay_min_seconds", "request_delay_max_seconds",
            ):
                self.assertEqual(settings[key], DEFAULT_CONFIG[key], key)
            ensure_config_file(settings)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), raw)

    def test_removing_a_local_override_restores_the_default_on_reload(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "config.json"
            config = load_config(path)
            config["page_size"] = 500
            ensure_config_file(config)
            self.assertEqual(ConfigStore(config).update(lambda current: current.pop("page_size")), 500)
            self.assertNotIn("page_size", config)
            self.assertEqual(load_config(path)["page_size"], DEFAULT_CONFIG["page_size"])

    def test_config_store_serializes_and_merges_nested_mutations(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "yt_library.config.json"
            config = load_config(config_path)
            store = ConfigStore(config)
            first_entered = threading.Event()
            release_first = threading.Event()
            second_started = threading.Event()
            second_entered = threading.Event()
            errors: list[BaseException] = []

            def run(mutation) -> None:
                try:
                    store.update(mutation)
                except BaseException as exc:
                    errors.append(exc)

            def update_search(updated: dict[str, object]) -> None:
                preferences = configured_sort_preferences(updated)
                preferences["search"] = "newest"
                updated["sort_preferences"] = preferences
                first_entered.set()
                release_first.wait(2)

            def update_liked(updated: dict[str, object]) -> None:
                second_entered.set()
                preferences = configured_sort_preferences(updated)
                preferences["liked"] = "most_watched"
                updated["sort_preferences"] = preferences

            def run_second() -> None:
                second_started.set()
                run(update_liked)

            first = threading.Thread(target=run, args=(update_search,))
            second = threading.Thread(target=run_second)
            first.start()
            self.assertTrue(first_entered.wait(1))
            second.start()
            self.assertTrue(second_started.wait(1))
            try:
                self.assertFalse(second_entered.wait(0.1))
            finally:
                release_first.set()
            first.join(2)
            second.join(2)

            self.assertFalse(first.is_alive())
            self.assertFalse(second.is_alive())
            self.assertEqual(errors, [])
            expected = {"search": "newest", "liked": "most_watched"}
            self.assertEqual(config["sort_preferences"], expected)
            payload = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["sort_preferences"], expected)

    def test_config_store_preserves_memory_and_file_when_replace_fails(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "yt_library.config.json"
            config = load_config(config_path)
            save_config(config)
            original_file = config_path.read_text(encoding="utf-8")
            store = ConfigStore(config)

            with patch(
                "yt_library.config.os.replace",
                side_effect=OSError("replace failed"),
            ):
                with self.assertRaisesRegex(OSError, "replace failed"):
                    store.update(
                        lambda updated: updated.__setitem__("page_size", 250)
                    )

            self.assertEqual(config["page_size"], 100)
            self.assertEqual(config_path.read_text(encoding="utf-8"), original_file)
            self.assertEqual(
                list(Path(temp_dir).glob(".yt_library.config.json.*.tmp")),
                [],
            )

    def test_plugin_configuration_preserves_settings_and_order(self) -> None:
        normalized = configured_plugins(
            {
                "plugins": {
                    " Subtitles ": {
                        "enabled": "yes",
                        "config": "../YT Subtitles/yt_subtitles.config.json",
                    },
                    "bad id": {"enabled": True},
                    "ignored": "invalid",
                    "llm": {"enabled": False},
                }
            }
        )

        self.assertEqual(list(normalized), ["subtitles", "llm"])
        self.assertEqual(
            normalized,
            {
                "subtitles": {
                    "enabled": True,
                    "config": "../YT Subtitles/yt_subtitles.config.json",
                },
                "llm": {"enabled": False},
            },
        )

    def test_declarative_normalizers_cover_typed_runtime_settings(self) -> None:
        self.assertLessEqual(set(CONFIG_NORMALIZERS), set(DEFAULT_CONFIG))
        normalized = normalize_config(dict(DEFAULT_CONFIG))

        for key in CONFIG_NORMALIZERS:
            with self.subTest(key=key):
                self.assertEqual(normalized[key], DEFAULT_CONFIG[key])
                self.assertIs(type(normalized[key]), type(DEFAULT_CONFIG[key]))

    def test_load_config_defaults_invalid_numeric_runtime_settings(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "yt_library.config.json"
            config_path.write_text(
                json.dumps(
                    {
                        "job_dispatch_delay_seconds": "invalid",
                        "request_delay_min_seconds": "NaN",
                        "request_delay_max_seconds": "invalid",
                        "youtube_max_in_flight": "invalid",
                        "archivarix_max_in_flight": 500,
                        "archivarix_request_timeout_seconds": "Infinity",
                        "archivarix_stream_timeout_seconds": 0,
                        "archivarix_retry_attempts": "invalid",
                        "archivarix_retry_backoff_seconds": -5,
                    }
                ),
                encoding="utf-8",
            )

            config = load_config(config_path)

            self.assertEqual(config["job_dispatch_delay_seconds"], 5.0)
            self.assertEqual(config["request_delay_min_seconds"], 6.0)
            self.assertEqual(config["request_delay_max_seconds"], 10.0)
            self.assertEqual(config["youtube_max_in_flight"], 10)
            self.assertEqual(config["archivarix_max_in_flight"], 20)
            self.assertEqual(config["archivarix_request_timeout_seconds"], 15.0)
            self.assertEqual(config["archivarix_stream_timeout_seconds"], 1.0)
            self.assertEqual(config["archivarix_retry_attempts"], 3)
            self.assertEqual(config["archivarix_retry_backoff_seconds"], 0.0)

    def test_cli_help_describes_supported_schema_upgrades(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "yt_library.config.json"
            with patch("sys.stdout", new_callable=io.StringIO) as stdout:
                with self.assertRaises(SystemExit) as raised:
                    cli.main(["--config", str(config_path), "--help"])

        self.assertEqual(raised.exception.code, 0)
        self.assertIn(
            "Initialize or upgrade the configured database schema",
            stdout.getvalue(),
        )

    def test_config_resolves_paths_relative_to_config_file(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "settings" / "yt_library.config.json"
            config_path.parent.mkdir()
            config_path.write_text(
                json.dumps(
                    {
                        "database": "data/library.sqlite3",
                        "youtube_cookies": "secrets/youtube.txt",
                        "cookies": "legacy-cookies.txt",
                        "pockettube_export": "legacy-pockettube.json",
                        "display_timezone": "America/Los_Angeles",
                        "proxy": "socks5h://127.0.0.1:1080",
                        "youtube_proxy": "socks5h://legacy-proxy:1080",
                    }
                ),
                encoding="utf-8",
            )

            config = load_config(config_path)

            from yt_library.config import config_path as resolve_config_path

            self.assertEqual(
                resolve_config_path(config, "database").resolve(),
                (config_path.parent / "data" / "library.sqlite3").resolve(),
            )
            self.assertEqual(config["display_timezone"], "America/Los_Angeles")
            self.assertTrue(config["use_proxy"])
            self.assertTrue(configured_use_proxy(config))
            self.assertEqual(
                configured_proxy_address(config),
                "socks5h://127.0.0.1:1080",
            )
            self.assertEqual(
                configured_proxy(config),
                "socks5h://127.0.0.1:1080",
            )
            self.assertEqual(configured_dispatch_mode(config), "delay")
            self.assertEqual(configured_job_dispatch_delay(config), 5.0)
            self.assertEqual(configured_request_delay_range(config), (6.0, 10.0))
            self.assertEqual(configured_youtube_max_in_flight(config), 10)
            self.assertEqual(configured_archivarix_max_in_flight(config), 1)
            self.assertEqual(configured_archivarix_request_timeout(config), 15.0)
            self.assertEqual(configured_archivarix_stream_timeout(config), 30.0)
            self.assertEqual(configured_archivarix_retry_attempts(config), 3)
            self.assertEqual(configured_archivarix_retry_backoff(config), 2.0)
            self.assertTrue(configured_archivarix_auto_retry(config))
            self.assertNotIn("cookies", config)
            self.assertNotIn("pockettube_export", config)
            self.assertNotIn("youtube_proxy", config)
            self.assertEqual(
                resolve_config_path(config, "youtube_cookies").resolve(),
                (config_path.parent / "secrets" / "youtube.txt").resolve(),
            )

    def test_configured_display_timezone_rejects_invalid_names(self) -> None:
        self.assertEqual(
            configured_display_timezone({"display_timezone": "America/Los_Angeles"}),
            "America/Los_Angeles",
        )
        self.assertEqual(configured_display_timezone({"display_timezone": ""}), "")
        self.assertEqual(
            configured_display_timezone({"display_timezone": "Pacific Standard Time"}),
            "UTC",
        )
        self.assertEqual(effective_display_timezone({"display_timezone": ""}), "UTC")
        self.assertEqual(configured_week_start({}), "sunday")
        self.assertEqual(configured_week_start({"week_start": "Monday"}), "monday")
        self.assertEqual(configured_week_start({"week_start": "tuesday"}), "sunday")
        self.assertTrue(configured_hide_empty_filters({}))
        self.assertTrue(configured_hide_empty_filters({"hide_empty_filters": "yes"}))
        self.assertFalse(configured_hide_empty_filters({"hide_empty_filters": False}))
        self.assertTrue(configured_archivarix_auto_retry({}))
        self.assertTrue(configured_archivarix_auto_retry({"archivarix_auto_retry": "yes"}))
        self.assertFalse(configured_archivarix_auto_retry({"archivarix_auto_retry": False}))
        self.assertEqual(configured_search_card_layout({}), "grid")
        self.assertEqual(configured_playlist_card_layout({}), "grid")
        self.assertEqual(configured_history_card_layout({}), "compact")
        self.assertEqual(configured_channel_playlisted_video_card_layout({}), "grid")
        self.assertEqual(configured_channel_playlist_card_layout({}), "grid")
        self.assertEqual(configured_channel_history_card_layout({}), "detailed")
        self.assertEqual(configured_page_size({}), 100)
        self.assertEqual(configured_page_size({"page_size": 250}), 250)
        self.assertEqual(configured_page_size({"page_size": 42}), 100)
        self.assertEqual(configured_partial_completion_min_percent({}), 1)
        self.assertEqual(
            configured_partial_completion_min_percent(
                {"partial_completion_min_percent": 65}
            ),
            65,
        )
        self.assertEqual(
            configured_partial_completion_min_percent(
                {"partial_completion_min_percent": 500}
            ),
            99,
        )
        self.assertEqual(configured_filter_preferences({}), {})
        self.assertEqual(
            configured_search_filter_tree_expanded({}),
            ["kind:videos", "kind:playlists", "kind:channels"],
        )
        self.assertEqual(
            configured_search_filter_tree_expanded(
                {
                    "search_filter_tree_expanded": [
                        "kind:videos",
                        "facet:uploaderCategory",
                        "kind:videos",
                        "bad node",
                    ]
                }
            ),
            ["kind:videos", "facet:uploaderCategory"],
        )
        self.assertEqual(configured_navigation_group_tree_collapsed({}), [])
        self.assertEqual(
            configured_navigation_group_tree_collapsed(
                {
                    "navigation_group_tree_collapsed": [
                        "playlist-group:parent",
                        "playlist-group:plugin-root:pockettube",
                        "channel-group:plugin-channel:pockettube:Adventure",
                        "playlist-group:parent",
                        "bad node",
                    ]
                }
            ),
            [
                "playlist-group:parent",
                "playlist-group:plugin-root:pockettube",
                "channel-group:plugin-channel:pockettube:Adventure",
            ],
        )
        self.assertTrue(valid_navigation_group_tree_node("playlist-group:parent"))
        self.assertTrue(
            valid_navigation_group_tree_node(
                "playlist-group:plugin-root:pockettube"
            )
        )
        self.assertTrue(
            valid_navigation_group_tree_node(
                "channel-group:plugin-channel:pockettube:Adventure"
            )
        )
        self.assertFalse(valid_navigation_group_tree_node("channel-group:"))
        self.assertFalse(valid_navigation_group_tree_node("bad node"))
        self.assertTrue(valid_search_filter_tree_node("facet:plugin-subtitles"))
        self.assertTrue(valid_search_filter_tree_node("facet:videoType-livestream"))
        self.assertFalse(valid_search_filter_tree_node("facet:bad node"))
        self.assertTrue(valid_filter_preference_key("plugins.subtitles.search"))
        self.assertTrue(
            valid_filter_preference_key("plugins.subtitles.filters.present_disabled")
        )
        self.assertTrue(valid_filter_preference_key("playlist_videos.unavailable"))
        self.assertTrue(valid_filter_preference_key("playlist_videos.removed"))
        self.assertTrue(valid_filter_preference_key("playlists.unavailable"))
        self.assertFalse(valid_filter_preference_key("playlists.removed"))
        self.assertFalse(valid_filter_preference_key("plugins.bad id.search"))
        self.assertFalse(valid_filter_preference_key("plugins.subtitles.filters.bad.key"))
        self.assertEqual(
            configured_filter_preferences(
                {
                    "filter_preferences": {
                        "videos.unavailable": True,
                        "completion.partial_below_minimum": False,
                        "channels.terminated": 1,
                        "plugins.subtitles.search": True,
                        "unknown.filter": True,
                    }
                }
            ),
            {"plugins.subtitles.search": True, "videos.unavailable": True},
        )
        self.assertEqual(configured_sort_preferences({}), {})
        self.assertEqual(
            configured_sort_preferences(
                {
                    "sort_preferences": {
                        "search": "most_watched",
                        "liked": "oldest",
                        "playlists": "title_desc",
                        "all-playlists": "newest",
                        "playlist": "title_desc",
                        "playlist-group": "invalid",
                        "unknown-context": "title",
                    }
                }
            ),
            {
                "search": "most_watched",
                "liked": "oldest",
                "playlists": "title_desc",
                "playlist": "title_desc",
            },
        )
        self.assertEqual(
            configured_search_card_layout({"search_card_layout": "detailed"}),
            "detailed",
        )
        self.assertEqual(
            configured_playlist_card_layout({"playlist_card_layout": "compact"}),
            "compact",
        )
        self.assertEqual(
            configured_history_card_layout({"history_card_layout": "invalid"}),
            "compact",
        )
        self.assertEqual(
            configured_channel_playlisted_video_card_layout(
                {"channel_playlisted_video_card_layout": "compact"}
            ),
            "compact",
        )
        self.assertEqual(
            configured_channel_playlist_card_layout(
                {"channel_playlist_card_layout": "compact"}
            ),
            "compact",
        )
        self.assertEqual(
            configured_channel_history_card_layout(
                {"channel_history_card_layout": "invalid"}
            ),
            "detailed",
        )
        self.assertEqual(
            configured_job_dispatch_delay({"job_dispatch_delay_seconds": -1}),
            0.0,
        )
        self.assertEqual(configured_proxy({"proxy": ""}), "")
        self.assertEqual(
            configured_proxy(
                {
                    "use_proxy": False,
                    "proxy": "socks5h://127.0.0.1:1080",
                }
            ),
            "",
        )
        self.assertFalse(
            configured_use_proxy(
                {
                    "use_proxy": False,
                    "proxy": "socks5h://127.0.0.1:1080",
                }
            )
        )
        with self.assertRaises(ValueError):
            configured_proxy({"proxy": "http://127.0.0.1:1080"})
        self.assertEqual(
            configured_dispatch_mode({"request_jitter_enabled": "yes"}),
            "throttle",
        )
        self.assertEqual(
            configured_request_delay_range(
                {
                    "request_delay_min_seconds": 6,
                    "request_delay_max_seconds": 2,
                }
            ),
            (6.0, 6.0),
        )
        self.assertEqual(configured_youtube_max_in_flight({"youtube_max_in_flight": 0}), 1)
        self.assertEqual(configured_youtube_max_in_flight({"youtube_max_in_flight": 5000}), 100)
        self.assertEqual(configured_archivarix_max_in_flight({"archivarix_max_in_flight": 5000}), 20)
        self.assertEqual(configured_archivarix_request_timeout({"archivarix_request_timeout_seconds": 0}), 1.0)
        self.assertEqual(configured_archivarix_stream_timeout({"archivarix_stream_timeout_seconds": 5000}), 300.0)
        self.assertEqual(configured_archivarix_retry_attempts({"archivarix_retry_attempts": 0}), 1)
        self.assertEqual(configured_archivarix_retry_attempts({"archivarix_retry_attempts": 500}), 10)
        self.assertEqual(configured_archivarix_retry_backoff({"archivarix_retry_backoff_seconds": -1}), 0.0)

    def test_daily_update_schedule_uses_display_timezone(self) -> None:
        config = {
            "display_timezone": "America/Los_Angeles",
            "update_frequency": "daily",
            "update_time": "09:30",
        }
        now = datetime(2026, 7, 31, 15, 0, tzinfo=timezone.utc)

        self.assertEqual(configured_update_frequency(config), "daily")
        self.assertEqual(configured_update_time(config), "09:30")
        self.assertTrue(valid_update_time("23:59"))
        self.assertFalse(valid_update_time("24:00"))
        self.assertEqual(
            next_update_at(config, now),
            datetime(2026, 7, 31, 16, 30, tzinfo=timezone.utc),
        )
        config["update_time"] = "07:30"
        self.assertEqual(
            next_update_at(config, now),
            datetime(2026, 8, 1, 14, 30, tzinfo=timezone.utc),
        )
        self.assertEqual(configured_update_frequency({}), "off")
        self.assertFalse(configured_admin_advanced({}))
        self.assertTrue(configured_admin_advanced({"admin_advanced": "yes"}))
        self.assertEqual(configured_update_time({}), "03:00")
        self.assertEqual(configured_update_time({"update_time": "later"}), "03:00")
        self.assertTrue(valid_update_frequency("hourly"))
        self.assertFalse(valid_update_frequency("weekly"))

    def test_hourly_update_schedule_uses_configured_minute(self) -> None:
        config = {"update_frequency": "hourly", "update_hour_minute": 17}

        self.assertEqual(
            next_update_at(
                config,
                datetime(2026, 7, 31, 15, 42, 30, tzinfo=timezone.utc),
            ),
            datetime(2026, 7, 31, 16, 17, tzinfo=timezone.utc),
        )
        self.assertEqual(
            next_update_at(
                config,
                datetime(2026, 7, 31, 15, 5, tzinfo=timezone.utc),
            ),
            datetime(2026, 7, 31, 15, 17, tzinfo=timezone.utc),
        )
        self.assertEqual(configured_update_hour_minute(config), 17)
        self.assertEqual(configured_update_hour_minute({}), 0)
        self.assertTrue(valid_update_hour_minute("59"))
        self.assertFalse(valid_update_hour_minute("60"))

    def test_load_config_rejects_invalid_proxy(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "yt_library.config.json"
            config_path.write_text(
                json.dumps(
                    {
                        "use_proxy": False,
                        "proxy": "http://127.0.0.1:1080",
                    }
                ),
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ValueError, "socks5"):
                load_config(config_path)

    def test_load_config_migrates_legacy_dispatch_and_request_delays(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "yt_library.config.json"
            config_path.write_text(
                json.dumps(
                    {
                        "request_jitter_enabled": True,
                        "youtube_request_interval_seconds": 4,
                        "archivarix_request_interval_seconds": 7,
                        "youtube_request_delay_min_seconds": 2,
                        "youtube_request_delay_max_seconds": 4,
                        "archivarix_request_delay_min_seconds": 6,
                        "archivarix_request_delay_max_seconds": 10,
                    }
                ),
                encoding="utf-8",
            )

            config = load_config(config_path)

            self.assertEqual(configured_dispatch_mode(config), "throttle")
            self.assertEqual(configured_job_dispatch_delay(config), 7.0)
            self.assertEqual(configured_request_delay_range(config), (6.0, 10.0))

            save_config(config)
            payload = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["dispatch_mode"], "throttle")
            self.assertEqual(payload["job_dispatch_delay_seconds"], 7.0)
            self.assertEqual(payload["request_delay_min_seconds"], 6.0)
            self.assertEqual(payload["request_delay_max_seconds"], 10.0)
            self.assertNotIn("request_jitter_enabled", payload)
            self.assertNotIn("youtube_request_interval_seconds", payload)
            self.assertNotIn("archivarix_request_delay_max_seconds", payload)

    def test_load_config_migrates_history_schedule_to_update_schedule(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "yt_library.config.json"
            config_path.write_text(
                json.dumps(
                    {
                        "history_fetch_daily": True,
                        "history_fetch_time": "04:30",
                    }
                ),
                encoding="utf-8",
            )

            config = load_config(config_path)
            self.assertEqual(configured_update_frequency(config), "daily")
            self.assertEqual(configured_update_time(config), "04:30")

            save_config(config)
            payload = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["update_frequency"], "daily")
            self.assertEqual(payload["update_time"], "04:30")
            self.assertNotIn("history_fetch_daily", payload)
            self.assertNotIn("history_fetch_time", payload)

    def test_load_config_migrates_daily_update_to_frequency(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "yt_library.config.json"
            config_path.write_text(
                json.dumps({"update_daily": True, "update_time": "10:34"}),
                encoding="utf-8",
            )

            config = load_config(config_path)
            self.assertEqual(configured_update_frequency(config), "daily")

            save_config(config)
            payload = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["update_frequency"], "daily")
            self.assertEqual(payload["update_time"], "10:34")
            self.assertNotIn("update_daily", payload)

    def test_migrate_creates_default_config_file(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "yt_library.config.json"
            db_path = Path(temp_dir) / "library.sqlite3"

            cli.main(["--config", str(config_path), "migrate", "--db", str(db_path)])

            self.assertTrue(config_path.exists())
            self.assertTrue(db_path.exists())
            self.assertTrue((Path(temp_dir) / "takeout").is_dir())
            payload = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["display_timezone"], "")
            self.assertEqual(payload["search_card_layout"], "grid")
            self.assertEqual(payload["playlist_card_layout"], "grid")
            self.assertEqual(payload["history_card_layout"], "compact")
            self.assertEqual(payload["channel_playlisted_video_card_layout"], "grid")
            self.assertEqual(payload["channel_playlist_card_layout"], "grid")
            self.assertEqual(payload["channel_history_card_layout"], "detailed")
            self.assertEqual(payload["sort_preferences"], {})
            self.assertEqual(payload["page_size"], 100)
            self.assertEqual(payload["partial_completion_min_percent"], 1)
            self.assertEqual(payload["filter_preferences"], {})
            self.assertEqual(
                payload["search_filter_tree_expanded"],
                ["kind:videos", "kind:playlists", "kind:channels"],
            )
            self.assertEqual(payload["navigation_group_tree_collapsed"], [])
            self.assertEqual(payload["update_frequency"], "off")
            self.assertEqual(payload["update_hour_minute"], 0)
            self.assertEqual(payload["update_time"], "03:00")
            self.assertFalse(payload["admin_advanced"])
            self.assertEqual(payload["host"], "127.0.0.1")
            self.assertEqual(payload["youtube_cookies"], "yt_cookies.txt")
            self.assertEqual(payload["archivarix_cookies"], "archivarix_cookies.txt")
            self.assertFalse(payload["use_proxy"])
            self.assertEqual(payload["proxy"], "")
            self.assertEqual(payload["dispatch_mode"], "delay")
            self.assertNotIn("youtube_proxy", payload)
            self.assertEqual(payload["job_dispatch_delay_seconds"], 5.0)
            self.assertEqual(payload["request_delay_min_seconds"], 6.0)
            self.assertEqual(payload["request_delay_max_seconds"], 10.0)
            self.assertEqual(payload["youtube_max_in_flight"], 10)
            self.assertEqual(payload["archivarix_max_in_flight"], 1)
            self.assertEqual(payload["archivarix_request_timeout_seconds"], 15.0)
            self.assertEqual(payload["archivarix_stream_timeout_seconds"], 30.0)
            self.assertEqual(payload["archivarix_retry_attempts"], 3)
            self.assertEqual(payload["archivarix_retry_backoff_seconds"], 2.0)
            self.assertNotIn("cookies", payload)
            self.assertNotIn("pockettube_export", payload)

    def test_new_config_creates_custom_takeout_directory_relative_to_config(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "settings" / "yt_library.config.json"
            config_path.parent.mkdir()
            config = load_config(config_path)
            config["takeout_dir"] = "imports/takeout"

            ensure_config_file(config)

            self.assertTrue(config_path.exists())
            self.assertTrue((config_path.parent / "imports" / "takeout").is_dir())

    def test_ensure_directory_recreates_missing_takeout_path(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            takeout_dir = Path(temp_dir) / "nested" / "takeout"

            created = ensure_directory(takeout_dir)

            self.assertEqual(created, takeout_dir)
            self.assertTrue(takeout_dir.is_dir())

    def test_cli_defaults_to_serve_command(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "yt_library.config.json"
            with patch("yt_library.cli.serve") as serve:
                result = cli.main(["--config", str(config_path)])

            self.assertEqual(result, 0)
            args = serve.call_args.args[0]
            self.assertEqual(args.command, "serve")
            self.assertEqual(Path(args.db).resolve(), (config_path.parent / "yt_library.sqlite3").resolve())
            self.assertEqual(Path(args.cookies).resolve(), (config_path.parent / "yt_cookies.txt").resolve())
            self.assertEqual(args.host, "127.0.0.1")


if __name__ == "__main__":
    unittest.main()
