"""Parser edges and progress guards for synthetic My Activity callbacks and RPC frames."""

import json
import unittest
from unittest.mock import Mock

from tests.activity_fixture import activity_page, activity_payload, activity_record, bootstrap_page
from yt_library.sources import my_activity as activity


STAMP = 1_785_376_234_140_162
ROW = activity_record(STAMP, "first", "One", "Watched", "https://youtu.be/abcdefghijk")
ERROR = activity.MyActivityError


class ActivityInputTests(unittest.TestCase):
    def test_callback_reader_handles_stray_script_escapes_and_reports_malformed_json(self) -> None:
        raw = json.dumps({"text": 'string } {"', "list": [{}]})
        parts = list(activity._callback_entries(
            "AF_initDataCallback({unrelated:1});" + (" " * 520) +
            "AF_initDataCallback({key:'irrelevant',data:" + raw + "});" + activity_page(ROW)
        ))
        self.assertEqual([key for key, data in parts], ["irrelevant", "ds:5"])
        self.assertEqual(parts[0][1], json.loads(raw))
        self.assertEqual(activity._balanced_json_value("  " + raw + "tail", 0), (raw, len(raw) + 2))
        for data, message in (("[1,", "incomplete"), ("text", "object or array"), ("[na]", "valid JSON")):
            with self.subTest(data=data), self.assertRaisesRegex(ERROR, message):
                list(activity._callback_entries("AF_initDataCallback({key:'bad', data:" + data))

    def test_invalid_identity_rejects_page_but_irrelevant_stable_rows_are_not_watches(self) -> None:
        for row in (None, [], ROW[:5], [*ROW[:5], None], [*ROW[:5], ""]):
            with self.subTest(row=row), self.assertRaisesRegex(ERROR, "stable tokens"):
                activity._activity_page_from_payload([[row], None])
        records = [ROW, [*ROW[:5], "short"], [*ROW[:4], False, "bool", *ROW[6:]],
                   [*ROW[:4], 50, "old", *ROW[6:]], [*ROW[:5], "not-list", *ROW[6:9], {}]]
        for action in ("Subscribed to", "Watched"):
            for url in ("https://example.test/channel/UC123", "https://youtube.com/"):
                records.append(activity_record(STAMP, f"{url}{action}", "Other", action, url))
        page = activity._activity_page_from_payload(activity_payload(records))
        self.assertEqual(page.activity_records, len(records))
        self.assertEqual([event.video_id for event in page.events], ["abcdefghijk"])
        self.assertEqual(page.subscription_events, [])

    def test_supported_channel_forms_and_saved_page_selection(self) -> None:
        actions = [
            activity_record(STAMP, str(i), "Creator", "Subscribed to:", "https://www.youtube.com/" + path)
            for i, path in enumerate(("channel/UCabc", "%40user", "c/a%20b", "user/legacy"))
        ]
        irrelevant = "AF_initDataCallback({key:'bad',data:{}});"
        subs = activity.parse_my_activity_subscription_events(irrelevant + activity_page(*actions))
        self.assertEqual({s.channel_id for s in subs}, {"UCabc", "@user", "c/a b", "user/legacy"})
        with self.assertRaisesRegex(ERROR, "no YouTube watch"):
            activity.parse_my_activity_watch_events(activity_page(*actions))
        with self.assertRaisesRegex(ERROR, "no activity rows"):
            activity.parse_my_activity_subscription_events(activity_page())

    def test_request_shape_and_login_session_are_validated_before_continuation(self) -> None:
        base = bootstrap_page(ROW)
        signature = '[[null,["youtube"]],null,100,null,[]]'
        for page, error in (
            (activity_page(ROW), "history RPC"),
            (base.replace("request:", "other:"), "no request template"),
            (base.replace(signature, "[bad]"), "template was invalid"),
            (base.replace(signature, "[1]"), "template changed shape"),
            (base.replace(signature, '[["other"],null]'), "no longer targets YouTube"),
        ):
            with self.subTest(error=error), self.assertRaisesRegex(ERROR, error):
                activity._data_service_request(page, "ds:5")
            with self.assertRaisesRegex(ERROR, "continuation metadata"):
                activity.parse_my_activity_bootstrap(page)

        for data, error in (
            ("", "did not expose"), ("WIZ_global_data={invalid}", "was invalid"),
            ("WIZ_global_data=[]", "changed shape"), ("WIZ_global_data={}", "incomplete"),
        ):
            with self.subTest(data=data), self.assertRaisesRegex(ERROR, error):
                activity.parse_my_activity_bootstrap(data + base.replace("WIZ_global_data", "unused"))

    def test_continuation_parser_rejects_an_unrelated_response_and_invalid_nested_json(self) -> None:
        for reply, error in (
            (")]}'", "no history data"),
            (json.dumps([["wrb.fr", "other", "[]"]]), "no history data"),
            (json.dumps([["wrb.fr", "rpc-id", "not-json"]]), "invalid JSON"),
        ):
            with self.subTest(reply=reply), self.assertRaisesRegex(ERROR, error):
                activity.parse_my_activity_continuation_response(reply, "rpc-id")

    def test_invalid_limit_and_cycle_are_detected_before_an_extra_request(self) -> None:
        first = activity._activity_page_from_payload(activity_payload([ROW], "a"))
        second = activity._activity_page_from_payload(activity_payload([[*ROW[:5], "next"]], "b"))
        third = activity._activity_page_from_payload(activity_payload([[*ROW[:5], "end"]], "a"))
        fetch = Mock(side_effect=[second, third])
        with self.assertRaisesRegex(ERROR, "at least 1"):
            activity._follow_my_activity_continuations(first, fetch, max_pages=0)
        fetch.assert_not_called()
        with self.assertRaisesRegex(ERROR, "loop"):
            activity._follow_my_activity_continuations(first, fetch, max_pages=3)
        self.assertEqual([c.args[0] for c in fetch.call_args_list], ["a", "b"])
