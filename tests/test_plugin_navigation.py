"""Validate navigation through bootstrap and both public group selectors."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from tests.library_fixture import CHANNEL, PLAYLIST, create_library
from tests.offline_service import OfflineService
from tests.plugin_fixture import StatePlugin, entry
from yt_library import plugins
from yt_library.config import load_config, save_config


ROOT = {"group_key": "root", "name": "Root"}
REST = {"group_key": "rest", "name": "Rest", "include_unmatched": True}


class GroupProvider(StatePlugin):
    browser_page = None
    capabilities = ("playlist_groups", "channel_groups")

    def __init__(self, plugin_id: str) -> None:
        self.plugin_id = plugin_id
        self.project_playlist_groups = Mock(return_value={"groups": [REST], "memberships": []})
        self.project_channel_groups = Mock(return_value={"groups": [REST], "memberships": []})


class NavigationTests(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = load_config(create_library(root / "library"))
        self.provider = GroupProvider("groups")
        self.other = GroupProvider("sibling")
        config["plugins"] = {"groups": True, "sibling": True, "disabled": False}
        self.host = OfflineService(save_config(config), entry_points=(entry(self.provider), entry(self.other)))
        self.manager = self.host.plugins
        self.addCleanup(self.manager.shutdown)

    def api(self, path: str) -> dict:
        with self.host.request("/api/" + path) as response:
            self.assertEqual(response.status, 200)
            return json.load(response)

    def test_nested_groups_filter_bootstrap_and_search_in_both_domains(self) -> None:
        for domain, prefix, canonical, groups, memberships in (
            ("playlist", "plugin:", PLAYLIST, "groups", "memberships"),
            ("channel", "plugin-channel:", CHANNEL, "channelGroups", "channelMemberships"),
        ):
            with self.subTest(domain=domain):
                project = getattr(self.provider, f"project_{domain}_groups")
                select = getattr(self.manager, f"{domain}_ids_for_group")
                key = prefix + "groups:"
                field = domain + "_id"
                project.return_value = {
                    "groups": [
                        dict(ROOT, group_key="leaf", parent_key="child"),
                        dict(ROOT, group_key="child", parent_key="root"), ROOT, REST,
                    ],
                    "memberships": [
                        {"group_key": "leaf", field: canonical, "position": "3"},
                        {"group_key": "root", field: "unknown"},
                    ],
                }
                project.reset_mock()
                self.assertIsNone(select("native"))
                project.assert_not_called()
                self.assertEqual(select(key + "root"), {canonical, "unknown"})
                self.assertEqual(select(key + "root", {canonical}), {canonical})
                self.assertEqual(select(key + "child"), {canonical})
                self.assertIsNone(select(key + "missing"))
                self.assertEqual(select(key + "rest"), set())
                details = self.api("bootstrap")
                local = [g for g in details[groups] if g.get("source_plugin_id") == "groups"]
                self.assertEqual(local[0]["parent_key"], key + "child")
                self.assertEqual(local[1]["parent_key"], key + "root")
                self.assertEqual([m for m in details[memberships] if m.get("source_plugin_id") == "groups"], [
                    {"group_key": key + "leaf", "position": 3, field: canonical, "source_plugin_id": "groups"},
                ])
                route = f"search?kinds={domain}&{domain}_group_key={prefix}"
                self.assertEqual(self.api(route + "groups:root")["total"], 1)
                self.assertEqual(self.api(route + "groups:rest")["total"], 0)
                self.assertEqual(self.api(route + "sibling:rest")["total"], 1)

    def test_projection_errors_do_not_leak_partial_groups_or_hide_siblings(self) -> None:
        def project(groups, members=()):
            return {"groups": groups, "memberships": members}

        member = {"group_key": "root", "playlist_id": PLAYLIST}
        for data, error in (
            ([], "projection must be"),
            (project("group"), "groups must be an iterable"),
            (project([], {}), "memberships must be an iterable"),
            (project([ROOT, 1]), "groups must be objects"),
            (project([dict(ROOT, group_key="a\nb")]), "valid group_key"),
            (project([ROOT, dict(ROOT, group_key=" root ")]), "duplicate"),
            (project([dict(ROOT, name="  ")]), "valid name"),
            (project([dict(ROOT, position="bad")]), "integers"),
            (project([dict(ROOT, position=-1)]), "nonnegative"),
            (project([dict(ROOT, include_unmatched=1)]), "boolean"),
            (project([dict(ROOT, parent_key="missing")]), "missing parent"),
            (project([dict(ROOT, parent_key="rest"), dict(REST, parent_key="root")]), "cycle"),
            (project([ROOT], [member, None]), "memberships must be objects"),
            (project([ROOT], [dict(member, group_key="missing")]), "unknown group"),
            (project([ROOT], [dict(member, playlist_id=" ")]), "require playlist_id"),
            (project([ROOT], [member, dict(member, position=1)]), "duplicate"),
            (project([ROOT], [dict(member, position="bad")]), "integers"),
            (project([ROOT], [dict(member, position=-1)]), "nonnegative"),
            (project([REST], [dict(member, group_key="rest")]), "cannot declare"),
        ):
            with self.subTest(data=data):
                self.provider.project_playlist_groups.return_value = data
                result = self.manager.project_playlist_groups({PLAYLIST})
                self.assertEqual([g["group_key"] for g in result["groups"]], ["plugin:sibling:rest"])
                self.assertEqual([m["source_plugin_id"] for m in result["memberships"]], ["sibling"])
                self.assertEqual([e["pluginId"] for e in result["errors"]], ["groups"])
                self.assertIn(error, result["errors"][0]["message"])

    def test_reports_overflow_on_explicit_and_derived_memberships(self) -> None:
        item = {"group_key": "root", "channel_id": CHANNEL}
        self.other.project_channel_groups.return_value = {"groups": [], "memberships": []}
        with patch.object(plugins, "PLUGIN_NAVIGATION_GROUP_LIMIT", 1):
            self.provider.project_channel_groups.return_value = {"groups": [ROOT, REST], "memberships": []}
            error, = self.api("bootstrap")["pluginChannelGroupErrors"]
            self.assertIn("more than 1 channel groups", error["message"])
        with patch.object(plugins, "PLUGIN_NAVIGATION_MEMBERSHIP_LIMIT", 1):
            self.provider.project_channel_groups.return_value = {
                "groups": [ROOT, REST], "memberships": [item, dict(item, channel_id="elsewhere")],
            }
            error, = self.manager.project_channel_groups()["errors"]
            self.assertIn("more than 1 channel memberships", error["message"])
            self.provider.project_channel_groups.return_value["memberships"] = [item]
            error, = self.manager.project_channel_groups({CHANNEL, "extra"})["errors"]
            self.assertIn("expands beyond", error["message"])

    def test_status_failures_are_distinct_from_skipped_providers(self) -> None:
        self.other.status = Mock(return_value={"state": "unavailable"})
        self.provider.status = Mock(return_value="invalid")
        result = self.manager.project_channel_groups()
        self.assertEqual(result["groups"], [])
        error, = result["errors"]
        self.assertEqual(error["pluginId"], "groups")
        self.assertIn("status must be", error["message"])
        self.other.project_channel_groups.assert_not_called()
        self.provider.project_channel_groups.assert_not_called()
        self.provider.status.side_effect = ValueError("bad text\ud800")
        error, = self.api("bootstrap")["pluginChannelGroupErrors"]
        self.assertIn("ValueError", error["message"])

    def test_deep_child_first_hierarchy_selects_only_descendants_without_recursion(self) -> None:
        depth = 1_500
        groups = [{"group_key": str(i), "parent_key": str(i - 1) if i else None, "name": str(i)}
                  for i in reversed(range(depth))]
        self.provider.project_playlist_groups.return_value = {
            "groups": groups, "memberships": [
                {"group_key": str(depth - 1), "playlist_id": PLAYLIST},
                {"group_key": "0", "playlist_id": "parent-only"},
            ],
        }
        self.assertEqual(self.manager.playlist_ids_for_group("plugin:groups:1"), {PLAYLIST})
        groups[-1]["parent_key"] = str(depth - 1)
        error, = self.manager.project_playlist_groups()["errors"]
        self.assertIn("cycle", error["message"])
