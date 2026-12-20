"""Exercise Archivarix lookups with synthetic session and event-stream responses."""

from contextlib import closing
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
import urllib.error
import urllib.request

from tests.library_fixture import CHANNEL, VIDEO, create_library
from tests.session_fixture import Response
from yt_library import core, workers
from yt_library.config import config_path, load_config


SESSION = '{"data":{"sseEndpointUrl":"/stream/123"}}'
QUOTA = "Archivarix daily search limit reached"
OWNER = "UC" + "a" * 22
OTHER = "UC" + "b" * 22
OWNER_URL = f"https://www.youtube.com/channel/{OWNER}"


def event(name: str, **fields: object) -> str:
    return f"event: search:{name}\ndata: {json.dumps(fields, ensure_ascii=False)}\n\n"


class SearchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.opener = Mock(spec=urllib.request.OpenerDirector)
        self.pace = self.enterContext(patch("yt_library.request_pacing.pace_outbound_request"))

    def respond(self, body: str, session: str = SESSION) -> tuple[Response, Response]:
        responses = (Response(session), Response(body))
        self.opener.open.side_effect = responses
        return responses

    def test_video_request_uses_session_timeouts_and_stops_at_the_requested_match(self) -> None:
        body = (
            ": heartbeat\n\nevent: search:video\n\ndata: invalid (event was reset)\n\n"
            "event: search:progress\ndata: ignored\n\n"
            + event("video", videoId="other")
            + event("video", videoId=VIDEO, title="A title • example", channelId="internal")
            + "event: search:video\ndata: invalid (stream should be closed)\n"
        )
        session, stream = self.respond(body)
        result = core.archivarix_lookup_video(VIDEO, self.opener, request_timeout=4, stream_timeout=9)
        self.assertEqual(result, {"videoId": VIDEO, "title": "A title • example", "channelId": "internal"})
        self.assertTrue(session.closed and stream.closed)
        self.assertEqual(self.pace.call_count, 2)
        post, get = self.opener.open.call_args_list
        start, read = post.args[0], get.args[0]
        self.assertEqual([post.kwargs, get.kwargs], [{"timeout": 4}, {"timeout": 9}])
        self.assertEqual(start.full_url, "https://tube.archivarix.net/api/search")
        self.assertEqual(json.loads(start.data), {"query": f"https://www.youtube.com/watch?v={VIDEO}"})
        self.assertEqual(start.get_method(), "POST")
        self.assertEqual(start.get_header("Content-type"), "application/json")
        self.assertEqual(read.full_url, "https://tube.archivarix.net/stream/123")
        self.assertEqual(read.get_header("Accept"), "text/event-stream")
        self.assertIn(VIDEO, read.get_header("Referer"))

    def test_channel_identity_resolution_fills_only_missing_video_fields_and_caches_per_caller(self) -> None:
        existing = {"channelTitle": "Embedded", "channelUrl": "channel URL",
                    "channelExternalId": CHANNEL, "channelThumbnailUrl": "thumbnail"}
        cache = {"42": {"channelTitle": "old"}}
        self.respond(
            event("channel_resolved", channelId="internal", channel="provisional")
            + event("channel_update", channelId=CHANNEL, channelTitle="Archive", thumbnailUrl="/thumb")
            + event("video", videoId=VIDEO, channelId="42", **existing)
        )
        result = core.archivarix_lookup_video(VIDEO, self.opener, channel_cache=cache)
        self.assertEqual(result, dict(existing, videoId=VIDEO, channelId="42"))
        fields = {"channelTitle": "Archive", "channelExternalId": CHANNEL,
                  "channelUrl": f"https://www.youtube.com/channel/{CHANNEL}",
                  "channelThumbnailUrl": "https://tube.archivarix.net/thumb"}
        self.assertEqual(cache, {"42": dict(fields, archivarixChannelId="42")})
        self.respond(event("video", videoId=VIDEO, channelId="42"))
        self.assertEqual(core.archivarix_lookup_video(VIDEO, self.opener, channel_cache=cache),
                         dict(fields, videoId=VIDEO, channelId="42"))
        self.respond(event("video", videoId=VIDEO, channelId="42"))
        self.assertEqual(core.archivarix_lookup_video(VIDEO, self.opener), {"videoId": VIDEO, "channelId": "42"})

    def test_partial_channel_updates_do_not_erase_earlier_video_identity(self) -> None:
        self.respond(
            event("channel_resolved", channelId=OWNER, channelTitle="Known", internalId=22)
            + event("channel_update", thumbnailUrl="/avatar", channelTitle="  ")
            + event("video", videoId=VIDEO, channelId=22)
        )
        video = core.archivarix_lookup_video(VIDEO, self.opener)
        self.assertEqual(video["channelExternalId"], OWNER)
        self.assertEqual(video["channelUrl"], f"https://www.youtube.com/channel/{OWNER}")
        self.assertEqual(video["channelTitle"], "Known")
        self.assertEqual(video["channelThumbnailUrl"], "https://tube.archivarix.net/avatar")

    def test_a_resolved_channel_cannot_leak_to_another_video_or_its_cache(self) -> None:
        for identity in ({"channelId": 22}, {"channelId": 24, "channelExternalId": OWNER},
                         {"channelId": OWNER}, {"channelId": 24, "channelUrl": OWNER_URL}):
            with self.subTest(identity=identity):
                cache = {}
                self.respond(
                    event("channel_resolved", channelId=OTHER, id=24, channelTitle="Other")
                    + event("video", videoId="other", channelId="24")
                    + event("video", videoId=VIDEO, **identity)
                )
                video = core.archivarix_lookup_video(VIDEO, self.opener, cache)
                self.assertEqual(video, dict(identity, videoId=VIDEO))
                self.assertEqual(cache["24"]["channelTitle"], "Other")
                self.assertEqual(set(cache), {"24"})

    def test_unrelated_update_cannot_stitch_two_channel_identities_together(self) -> None:
        self.respond(
            event("channel_resolved", channelId=OWNER, internalId=22, channelTitle="Owner")
            + event("channel_update", internalId=24, thumbnailUrl="/other")
            + event("video", videoId=VIDEO, channelId=22)
        )
        result = core.archivarix_lookup_video(VIDEO, self.opener)
        self.assertEqual(result["channelTitle"], "Owner")
        self.assertNotIn("channelThumbnailUrl", result)

    def test_an_unlabeled_channel_can_only_follow_the_first_video_channel(self) -> None:
        self.respond(
            event("channel_resolved", channelTitle="Other", channelId=OTHER)
            + event("video", videoId="other", channelId=24)
            + event("video", videoId=VIDEO, channelId=22)
        )
        result = core.archivarix_lookup_video(VIDEO, self.opener)
        self.assertEqual(result, {"videoId": VIDEO, "channelId": 22})

    def test_malformed_search_results_are_not_authoritative_misses(self) -> None:
        for body in ("event: search:video\ndata: null\n\n", event("video"), event("video", videoId=["other"])):
            with self.subTest(body=body):
                self.respond(body + event("complete"))
                with self.assertRaises(OSError):
                    core.archivarix_lookup_video(VIDEO, self.opener)

    def test_handle_fallback_uses_the_channel_id_already_observed_on_youtube(self) -> None:
        self.respond(event("channel_resolved", channelId=OTHER, channelTitle="Unrelated", thumbnailUrl="/other"))
        page = ('<script>var ytInitialData = {"metadata":{"channelMetadataRenderer":'
                '{"externalId":"' + OWNER + '","title":"Owner"}}};</script>')
        with (
            patch.object(core, "request_text", return_value=page),
            patch.object(core, "network_opener", return_value=self.opener),
            patch.object(core, "cache_channel_thumbnail", return_value=""),
        ):
            metadata = core.fetch_channel_metadata(object(), "@owner", Path("unused"))
        self.assertEqual(json.loads(self.opener.open.call_args_list[0].args[0].data), {"query": OWNER})
        self.assertEqual(metadata["channel_id"], OWNER)
        self.assertEqual(metadata["channel_thumbnail_url"], "")
        self.assertEqual(metadata["requested_channel_reference"], "@owner")

    def test_direct_channel_search_accepts_only_compatible_identity_evidence(self) -> None:
        unrelated = event("channel_resolved", channelId=OTHER, channelTitle="Other", id=24,
                          thumbnailUrl="/other", channelStatus="deleted")
        self.respond(unrelated + event("channel_update", channelTitle="Still other") + event("video", channelId=24))
        self.assertEqual(core.archivarix_lookup_channel(OWNER, self.opener), {})
        self.respond(
            unrelated
            + event("channel_resolved", channelId=OWNER, channelTitle="Owner", id=22)
            + event("channel_update", channelId=OTHER, thumbnailUrl="/other", channelStatus="deleted")
            + event("video", channelId=24)
        )
        result = core.archivarix_lookup_channel(OWNER, self.opener)
        self.assertEqual(result, {
            "channelTitle": "Owner", "channelExternalId": OWNER, "channelUrl": OWNER_URL, "archivarixChannelId": "22",
        })
        self.respond(event("channel_resolved", channelUrl=OWNER_URL, channelTitle="From URL") + event("video", channelId=15))
        result = core.archivarix_lookup_channel("@example", self.opener)
        self.assertEqual(result["archivarixChannelId"], "15")
        self.assertEqual(result["channelTitle"], "From URL")

    def test_channel_search_collects_partial_updates_and_honors_existing_completion_points(self) -> None:
        self.assertEqual(core.archivarix_lookup_channel("", self.opener), {})
        self.opener.open.assert_not_called()
        resolved = event("channel_resolved", channelId=CHANNEL, channel="Channel", id=12,
                         channelStatus=" deleted ", aliases=["A", "B"], description="Details")
        fields = {"channelTitle": "Channel", "channelExternalId": CHANNEL,
                  "channelUrl": f"https://www.youtube.com/channel/{CHANNEL}", "archivarixChannelId": "12",
                  "channelStatus": "deleted", "channelAliases": "A, B", "channelDescription": "Details"}
        for tail, updates in (
            (event("channel_update", avatarLocalUrl="/image") + event("video", channelId="ignored"),
             {"channelThumbnailUrl": "https://tube.archivarix.net/image"}),
            (event("video", channelId=27), {}),
            (event("video"), {}),
            (event("complete"), {}),
            (event("error"), {}),
            ("", {}),
        ):
            with self.subTest(tail=tail):
                self.opener.reset_mock()
                session, stream = self.respond(":heartbeat\n\n" + event("progress") + resolved + tail)
                self.assertEqual(core.archivarix_lookup_channel(CHANNEL, self.opener), fields | updates)
                self.assertTrue(session.closed and stream.closed)
                post, get = self.opener.open.call_args_list
                self.assertEqual(json.loads(post.args[0].data), {"query": CHANNEL})
                self.assertEqual(get.args[0].get_header("Referer"), f"https://tube.archivarix.net/?q={CHANNEL}")
                self.assertEqual([post.kwargs["timeout"], get.kwargs["timeout"]], [20, 25])

    def test_explicit_completion_and_quota_are_different_from_failed_video_searches(self) -> None:
        self.respond(event("video", videoId="other") + event("complete"))
        self.assertIsNone(core.archivarix_lookup_video(VIDEO, self.opener))
        session, _ = self.respond("", "Limit reached: 500 searches per day")
        with self.assertRaisesRegex(core.ArchivarixQuotaExceeded, QUOTA):
            core.archivarix_lookup_video(VIDEO, self.opener)
        self.assertTrue(session.closed)
        for body, session in ((event("error", message="failed"), SESSION), ("", SESSION),
                              (event("video", videoId="other"), SESSION), ("", '{"data":{}}'),
                              ("", "[]"), ("", '{"data":null}'), ("", '{"data":{"sseEndpointUrl":"  "}}')):
            with self.subTest(body=body, session=session):
                self.respond(body, session)
                with self.assertRaises(OSError):
                    core.archivarix_lookup_video(VIDEO, self.opener)

    def test_channel_without_a_search_session_returns_no_fields(self) -> None:
        self.respond("", '{"data":{}}')
        self.assertEqual(core.archivarix_lookup_channel(CHANNEL, self.opener), {})
        self.assertEqual(self.opener.open.call_count, 1)

    def test_full_text_search_uses_an_independent_request_and_ignores_non_list_results(self) -> None:
        for payload in ('{"data":{"videos":null}}', 'null', '{"data":null}', '[]'):
            self.opener.open.side_effect = [Response(payload)]
            with self.subTest(payload=payload):
                self.assertEqual(core.archivarix_search_deleted("an example", opener=self.opener), [])
        self.assertIn("status=deleted", self.opener.open.call_args.args[0].full_url)

    def test_url_timeout_without_a_nested_exception_is_still_retryable(self) -> None:
        self.assertTrue(core.archivarix_timeout_error(urllib.error.URLError("Operation timed out")))
        self.assertFalse(core.archivarix_timeout_error(urllib.error.URLError("connection reset")))

    def test_cancellation_before_and_during_a_video_search_closes_the_stream(self) -> None:
        stopped = threading.Event()
        stopped.set()
        self.assertIsNone(core.archivarix_lookup_video(VIDEO, self.opener, stop_event=stopped))
        self.opener.open.assert_not_called()

        class Interrupted(Response):
            def __next__(self):
                stopped.set()
                return super().__next__()

        stopped.clear()
        stream = Interrupted(event("video", videoId=VIDEO))
        self.opener.open.side_effect = [Response(SESSION), stream]
        with patch.object(core, "cache_archivarix_thumbnail", return_value=""):
            result = core.recover_archivarix_video(VIDEO, Path("unused"), self.opener, stop_event=stopped)
        self.assertTrue(stream.closed)
        self.assertEqual(result[3:], ("stopped", "Stop requested"))

    def test_http_quota_responses_are_recognized_without_leaking_the_error_body(self) -> None:
        for readable in (True, False):
            with self.subTest(readable=readable):
                body = Response("limit reached\nother text")
                if not readable:
                    body.close()
                with closing(urllib.error.HTTPError("https://example.test", 403, "Forbidden", {}, body)) as error:
                    self.assertEqual(core.archivarix_http_error_message(error), QUOTA if readable else "")


class RecoveryStreamTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.database = config_path(load_config(create_library(self.root / "library")), "database")
        self.db = self.enterContext(closing(core.connect(self.database)))
        self.enterContext(patch.object(workers.recovery, "archivarix_session_status", return_value=core.SessionCheck("valid")))
        self.opener = Mock(spec=urllib.request.OpenerDirector)
        self.enterContext(patch.object(workers.recovery, "load_cookie_opener", return_value=self.opener))
        self.enterContext(patch.object(core, "cache_archivarix_thumbnail", return_value=""))
        self.enterContext(patch("yt_library.request_pacing.pace_outbound_request"))
        with self.db:
            self.db.execute("UPDATE video_recovery SET media_available=1, archivarix_status='DELETED_FULL_META'")
            self.assertTrue(core.enqueue_placeholder_recovery_item(self.db, video_id=VIDEO, manual=True))

    def attempt(self, run_id: str, body: str, session: str = SESSION) -> tuple:
        self.opener.open.side_effect = [Response(session), Response(body)]
        workers.PlaceholderRecoveryWorker()._run(run_id, self.database, self.root / "cookies", self.root / "thumbs")
        return tuple(self.db.execute(
            "SELECT status,recovery_status FROM placeholder_recovery_worker_runs WHERE run_id=?", (run_id,),
        ).fetchone())

    def evidence(self) -> tuple:
        return tuple(self.db.execute(
            """SELECT r.search_status,r.archivarix_status,r.media_available,v.availability,v.is_playable
               FROM video_recovery r JOIN videos v USING(video_id) WHERE r.video_id=?""", (VIDEO,),
        ).fetchone())

    def test_failed_search_retains_the_job_and_evidence_until_a_completed_retry(self) -> None:
        for run_id, body, session in (
            ("incomplete", ": heartbeat\n", SESSION),
            ("failed", event("error", message="provider error"), SESSION),
            ("missing", "", '{"data":{}}'),
        ):
            with self.subTest(run_id=run_id):
                self.assertEqual(self.attempt(run_id, body, session), ("blocked", "error"))
                self.assertEqual(core.worker_queue_count(self.db), 1)
                self.assertEqual(core.external_service_block(self.db, "archivarix")["reason_code"], "request_error")
                self.assertEqual(self.evidence(), ("error", "DELETED_FULL_META", 1, "public", 1))
        self.assertEqual(self.attempt("complete", event("complete")), ("complete", "not_found"))
        self.assertEqual(self.evidence(), ("not_found", "NOT_FOUND", 1, "public", 1))
        self.assertEqual(core.worker_queue_count(self.db), 0)

    def test_stream_quota_preserves_prior_evidence_and_uses_the_daily_hold(self) -> None:
        self.assertEqual(self.attempt("quota", event("error", message="Limit reached: 500 searches per day")),
                         ("blocked", "rate_limited"))
        block = core.external_service_block(self.db, "archivarix")
        self.assertEqual(block["reason_code"], "rate_limited")
        self.assertTrue(block["retry_eligible"])
        self.assertEqual(core.worker_queue_count(self.db), 1)
        self.assertEqual(self.evidence(), ("rate_limited", "DELETED_FULL_META", 1, "public", 1))

    def test_transport_rate_limit_stops_without_a_daily_quota_result(self) -> None:
        body = Response("limited")
        self.opener.open.side_effect = [Response(SESSION), urllib.error.HTTPError("https://example.test", 429, "", {}, body)]
        workers.PlaceholderRecoveryWorker()._run("http", self.database, self.root / "cookies", self.root / "thumbs")
        self.assertTrue(body.closed)
        self.assertEqual(core.worker_queue_count(self.db), 1)
        self.assertIsNone(self.db.execute("SELECT searched_at FROM video_recovery").fetchone()[0])
        self.assertFalse(core.external_service_block(self.db, "archivarix")["blocked"])
        self.assertEqual(self.db.execute("SELECT status FROM placeholder_recovery_worker_runs").fetchone()[0], "stopped")

    def test_requested_video_finishes_without_waiting_for_the_end_of_a_search(self) -> None:
        result = event("video", videoId=VIDEO, status="DELETED_PARTIAL_META")
        self.assertEqual(self.attempt("found", result), ("complete", "found"))
        self.assertEqual(self.evidence(), ("found", "DELETED_PARTIAL_META", 0, "public", 1))
        self.assertEqual(core.worker_queue_count(self.db), 0)

    def test_recovery_writes_archive_identity_without_claiming_youtube_channel_status(self) -> None:
        video_id = "example0042"
        channel_id = "UCarchive"
        with self.db:
            core.save_video_recovery(self.db, video_id, {
                "title": "Archive title",
                "description": "Video description",
                "channelExternalId": channel_id,
                "channelTitle": "Archive Channel",
                "channelUrl": f"https://www.youtube.com/channel/{channel_id}",
                "channelDescription": "Channel description",
                "channelAliases": "youtube.com/@archive",
                "channelThumbnailUrl": "https://example.test/avatar.jpg",
                "channelThumbnailPath": "archivarix_thumbs/example0042_channel.jpg",
                "channelId": "12345",
                "channelStatus": "deleted",
                "channelStatusReason": "Archive observation",
                "duration": 488,
                "viewCount": 399359,
                "uploadDate": "2025-03-20",
                "status": "DELETED_FULL_META",
            }, "found", "")
        row = self.db.execute(
            """SELECT v.channel_id,v.title,v.description,v.duration_text,
                      c.title,c.description,c.aliases,c.archivarix_channel_id,c.status,c.status_reason,
                      r.archivarix_channel_id,r.archivarix_status
                 FROM videos v JOIN channels c USING(channel_id) JOIN video_recovery r USING(video_id)
                WHERE video_id=?""", (video_id,),
        ).fetchone()
        self.assertEqual(tuple(row), (
            channel_id, "Archive title", "Video description", "8:08", "Archive Channel",
            "Channel description", "youtube.com/@archive", "12345", "", "", "12345", "DELETED_FULL_META",
        ))

    def test_worker_does_not_attach_an_unrelated_channel_to_the_library(self) -> None:
        result = (
            event("channel_resolved", channelId=OTHER, id=24, channelTitle="Other", channelStatus="deleted")
            + event("video", videoId=VIDEO, channelId=22, status="DELETED_FULL_META")
        )
        self.assertEqual(self.attempt("unrelated", result), ("complete", "found"))
        self.assertIsNone(self.db.execute("SELECT 1 FROM channels WHERE channel_id=?", (OTHER,)).fetchone())
        row = self.db.execute(
            """SELECT v.channel_id,r.archivarix_channel_id FROM videos v
               JOIN video_recovery r USING(video_id) WHERE video_id=?""", (VIDEO,),
        ).fetchone()
        self.assertEqual(tuple(row), (CHANNEL, "22"))
        self.assertEqual(self.evidence(), ("found", "DELETED_FULL_META", 0, "public", 1))

    def test_invalid_video_payload_is_not_saved_as_a_completed_miss(self) -> None:
        status = self.attempt("incomplete", event("video") + event("complete"))
        self.assertEqual(status, ("blocked", "error"))
        self.assertEqual(core.worker_queue_count(self.db), 1)
        self.assertEqual(self.evidence(), ("error", "DELETED_FULL_META", 1, "public", 1))
