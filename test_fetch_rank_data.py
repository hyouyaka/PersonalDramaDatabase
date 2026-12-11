import copy
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlparse

import requests

import fetch_rank_data
import upstash_v2
from test_upstash_v2 import FakeUpstash


class RankFetch418CheckpointTests(unittest.TestCase):
    def setUp(self):
        # Checkpoint cases use empty archives; archive validation has its own tests.
        archives = patch.object(fetch_rank_data, "load_archived_drama_ids",
                                return_value={"missevan": set(), "manbo": set()})
        archives.start()
        self.addCleanup(archives.stop)

    def _progress(self, *, missevan_pending=None, manbo_pending=None):
        return {
            "missevan": {
                "target_ids": ["1", "2"],
                "pending_ids": list(missevan_pending or []),
                "danmaku_ids": ["1", "2"],
                "deferred_danmaku_ids": [],
            },
            "manbo": {
                "target_ids": ["m1"],
                "pending_ids": list(manbo_pending or []),
                "danmaku_ids": ["m1"],
            },
        }

    def _store(self):
        return {
            "_meta": {},
            "missevan": {"ranks": {}, "dramas": {}},
            "manbo": {"ranks": {}, "dramas": {}},
        }

    def test_checkpoint_expiry_is_anchored_to_first_418(self) -> None:
        first = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
        invocation = fetch_rank_data.checkpoint_invocation(("missevan",), skip_danmaku=False, force=True)
        initial = fetch_rank_data.build_418_checkpoint(
            self._store(),
            self._progress(missevan_pending=["2"]),
            invocation,
            resume_hours=3,
            now=first,
        )
        repeated = fetch_rank_data.build_418_checkpoint(
            self._store(),
            self._progress(missevan_pending=["2"]),
            invocation,
            resume_hours=3,
            first_rate_limited_at=initial["first_rate_limited_at"],
            now=first + timedelta(hours=2),
        )

        self.assertEqual(repeated["first_rate_limited_at"], initial["first_rate_limited_at"])
        self.assertEqual(repeated["expires_at"], initial["expires_at"])

    def test_checkpoint_preserves_per_metric_success_markers_for_resume(self) -> None:
        store = self._store()
        store["missevan"]["dramas"]["1"] = {
            "view_count": 120,
            "_metric_fetched_at": {"view_count": "2026-09-29T02:00:00+00:00"},
        }
        invocation = fetch_rank_data.checkpoint_invocation(("missevan",), skip_danmaku=False, force=True)
        payload = fetch_rank_data.build_418_checkpoint(
            store,
            self._progress(missevan_pending=["2"]),
            invocation,
            resume_hours=3,
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "checkpoint.json"
            fetch_rank_data.save_418_checkpoint_atomic(path, payload)
            resumed = fetch_rank_data.load_418_checkpoint(
                path,
                resume_hours=3,
                expected_platforms=("missevan",),
                skip_danmaku=False,
            )

        self.assertEqual(
            resumed["store"]["missevan"]["dramas"]["1"]["_metric_fetched_at"],
            {"view_count": "2026-09-29T02:00:00+00:00"},
        )

    def test_expired_checkpoint_is_deleted(self) -> None:
        first = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
        invocation = fetch_rank_data.checkpoint_invocation(("missevan",), skip_danmaku=False, force=True)
        payload = fetch_rank_data.build_418_checkpoint(
            self._store(),
            self._progress(missevan_pending=["2"]),
            invocation,
            resume_hours=3,
            now=first,
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "checkpoint.json"
            fetch_rank_data.save_418_checkpoint_atomic(path, payload)
            loaded = fetch_rank_data.load_418_checkpoint(
                path,
                resume_hours=3,
                expected_platforms=("missevan",),
                skip_danmaku=False,
                now=first + timedelta(hours=3, seconds=1),
            )

            self.assertIsNone(loaded)
            self.assertFalse(path.exists())

    def test_incompatible_or_malformed_checkpoint_is_deleted(self) -> None:
        invocation = fetch_rank_data.checkpoint_invocation(("missevan",), skip_danmaku=False, force=True)
        payload = fetch_rank_data.build_418_checkpoint(
            self._store(),
            self._progress(missevan_pending=["2"]),
            invocation,
            resume_hours=3,
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "checkpoint.json"
            fetch_rank_data.save_418_checkpoint_atomic(path, payload)
            self.assertIsNone(fetch_rank_data.load_418_checkpoint(
                path,
                resume_hours=3,
                expected_platforms=("missevan",),
                skip_danmaku=True,
            ))
            self.assertFalse(path.exists())

            path.write_text("{broken", encoding="utf-8")
            self.assertIsNone(fetch_rank_data.load_418_checkpoint(
                path,
                resume_hours=3,
                expected_platforms=("missevan",),
                skip_danmaku=False,
            ))
            self.assertFalse(path.exists())

    def test_418_saves_only_pending_ids_after_parallel_manbo_finishes(self) -> None:
        store = self._store()
        with tempfile.TemporaryDirectory() as temp_dir:
            checkpoint_path = Path(temp_dir) / "checkpoint.json"

            def fake_missevan(_requester, _ids, _store, **kwargs):
                kwargs["pending_ids"].discard("1")
                raise RuntimeError("HTTP_418")

            def fake_manbo(_ids, _store, **kwargs):
                kwargs["pending_ids"].clear()

            with (
                patch.object(sys, "argv", ["fetch_rank_data.py", "--force", "--resume-418-hours", "3"]),
                patch.object(fetch_rank_data, "RANK_FETCH_418_CHECKPOINT_PATH", checkpoint_path),
                patch.object(fetch_rank_data, "load_initial_rank_store", return_value=store),
                patch.object(fetch_rank_data, "fetch_missevan_ranks", return_value=({"1", "2"}, {"1", "2"}, set())),
                patch.object(fetch_rank_data, "fetch_manbo_ranks", return_value={"m1"}),
                patch.object(fetch_rank_data, "load_ongoing_drama_ids", return_value=set()),
                patch.object(fetch_rank_data, "collect_manbo_danmaku_target_ids", return_value={"m1"}),
                patch.object(fetch_rank_data, "fetch_missevan_drama_details", side_effect=fake_missevan),
                patch.object(fetch_rank_data, "fetch_manbo_drama_details", side_effect=fake_manbo),
                patch.object(fetch_rank_data, "save_json"),
                patch("builtins.print"),
            ):
                with self.assertRaisesRegex(RuntimeError, "HTTP_418"):
                    fetch_rank_data.main()

            payload = json.loads(checkpoint_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["progress"]["missevan"]["pending_ids"], ["2"])
            self.assertEqual(payload["progress"]["manbo"]["pending_ids"], [])

    def test_daily_missevan_fallback_updates_only_the_playback_observation(self) -> None:
        store = self._store()
        entry = {"name": "活跃作品", "view_count": 100, "PaidEpisodesCount": 5, "danmaku_uid_count": 20}
        store["missevan"]["dramas"]["361"] = entry
        requester = Mock()
        requester.request_json.side_effect = [
            RuntimeError("HTTP 403"),
            {"info": {
                "drama": {"id": 361, "view_count": 150},
                "episodes": {"episode": []},
            }},
        ]
        with (
            patch.object(fetch_rank_data, "_load_upstash_json", return_value={
                "361": {"dramaId": 361, "title": "活跃作品", "soundIds": ["85214"]},
            }),
            patch.object(fetch_rank_data, "now_iso", return_value="2026-12-10T12:00:00+00:00"),
            patch.object(fetch_rank_data, "save_json"),
            patch("builtins.print"),
        ):
            fetch_rank_data.fetch_missevan_drama_details(requester, {"361"}, store, skip_danmaku=False)

        self.assertEqual(entry["view_count"], 150)
        self.assertIsNone(entry["PaidEpisodesCount"])
        self.assertIsNone(entry["danmaku_uid_count"])
        self.assertEqual(set(entry["_metric_fetched_at"]), {"view_count"})
        observed = fetch_rank_data._build_metric_payload(
            store, "missevan", "2026-12-10", "2026-12-10T12:01:00+00:00"
        )["dramas"]["361"]
        self.assertEqual(observed["view_count"], 150)
        self.assertIsNone(observed["PaidEpisodesCount"])
        self.assertIsNone(observed["danmaku_uid_count"])
        self.assertTrue(observed["danmaku_uid_unavailable"])
        requester.request_json.assert_called_with("https://www.missevan.com/dramaapi/getdramabysound?sound_id=85214")
        self.assertEqual(requester.request_json.call_count, 2)

    def test_daily_missevan_keeps_confirmed_zero_episodes_when_view_fallback_fails(self) -> None:
        store = self._store()
        entry = {"name": "作品", "view_count": 100, "PaidEpisodesCount": 5, "danmaku_uid_count": 42}
        store["missevan"]["dramas"]["361"] = entry
        requester = Mock()
        requester.request_json.side_effect = [
            {"info": {
                "drama": {"id": 361, "name": "作品", "catalog": 89},
                "episodes": {"episode": []},
            }},
            RuntimeError("HTTP 403"),
            {},
            {},
        ]
        with (
            patch.object(fetch_rank_data, "_load_upstash_json",
                         return_value={"361": {"title": "作品", "soundIds": ["85214"]}}),
            patch("platform_sync.load_json", return_value=[361]),
            patch.object(fetch_rank_data, "now_iso", return_value="2026-12-10T12:00:00+00:00"),
            patch.object(fetch_rank_data, "save_json"),
            patch.object(fetch_rank_data.requests, "get") as get_danmaku,
            patch("builtins.print"),
        ):
            fetch_rank_data.fetch_missevan_drama_details(requester, {"361"}, store, skip_danmaku=False)

        self.assertEqual(requester.request_json.call_args_list[1].args[0],
                         "https://www.missevan.com/dramaapi/getdramabysound?sound_id=85214")
        get_danmaku.assert_not_called()
        self.assertEqual(entry["view_count"], 100)
        self.assertEqual(entry["PaidEpisodesCount"], 0)
        self.assertEqual(entry["danmaku_uid_count"], 0)
        observed = fetch_rank_data._build_metric_payload(
            store, "missevan", "2026-12-10", "2026-12-10T12:01:00+00:00"
        )["dramas"]["361"]
        self.assertIsNone(observed["view_count"])
        self.assertEqual(observed["PaidEpisodesCount"], 0)
        self.assertEqual(observed["danmaku_uid_count"], 0)

    def test_daily_missevan_danmaku_retry_waits_for_usable_episode_data(self) -> None:
        drama = {"id": 361, "name": "作品", "catalog": 89, "view_count": 100}
        valid_episodes = {"episode": [{"sound_id": "85214", "need_pay": 1}]}
        for unavailable_episodes in ({}, {"episode": [{"sound_id": "85214", "price": 0.0}]}):
            with self.subTest(unavailable_episodes=unavailable_episodes):
                store = self._store()
                entry = {"name": "作品", "danmaku_uid_count": 42}
                store["missevan"]["dramas"]["361"] = entry
                pending = {"361"}
                detail_responses = iter((valid_episodes, unavailable_episodes, valid_episodes))
                detail_requests = []

                def request_json(url):
                    if "getdrama?" in url:
                        detail_requests.append(url)
                        return {"info": {"drama": drama, "episodes": next(detail_responses)}}
                    return {}

                requester = Mock()
                requester.request_json.side_effect = request_json
                recovered = Mock(text='<i><d p="0,0,0,0,0,0,u1"/><d p="0,0,0,0,0,0,u2"/></i>')
                with (
                    patch.object(fetch_rank_data.requests, "get", side_effect=[
                        requests.Timeout("danmaku timed out"), recovered,
                    ]) as get_danmaku,
                    patch.object(fetch_rank_data.time, "sleep"),
                    patch.object(fetch_rank_data, "save_json"),
                    patch.object(fetch_rank_data, "now_iso", return_value="2026-12-10T12:00:00+00:00"),
                    patch("builtins.print") as log,
                ):
                    fetch_rank_data.fetch_missevan_drama_details(
                        requester, {"361"}, store, skip_danmaku=False, pending_ids=pending,
                    )

                self.assertEqual(len(detail_requests), 3)
                self.assertEqual(get_danmaku.call_count, 2)
                self.assertEqual(pending, set())
                self.assertEqual(entry["danmaku_uid_count"], 2)
                self.assertEqual(entry["PaidEpisodesCount"], 1)
                observed = fetch_rank_data._build_metric_payload(
                    store, "missevan", "2026-12-10", "2026-12-10T12:01:00+00:00"
                )["dramas"]["361"]
                self.assertEqual(observed["danmaku_uid_count"], 2)
                messages = [request.args[0] for request in log.call_args_list]
                self.assertTrue(any("retry 1/3 ERROR on 361" in message for message in messages))
                self.assertIn("  [missevan] retry 2/3 (1/1) drama 361: ok", messages)

    def test_daily_missevan_exhausted_retries_preserve_confirmed_paid_observation(self) -> None:
        store = self._store()
        entry = {"name": "作品", "danmaku_uid_count": 42}
        store["missevan"]["dramas"]["361"] = entry
        pending = {"361"}
        drama = {"id": 361, "name": "作品", "catalog": 89, "view_count": 100}
        capture_time = "2026-12-10T12:00:00+00:00"
        retry_time = "2026-12-10T12:01:00+00:00"
        attempts = 0
        requester = Mock()

        def request_json(url):
            nonlocal attempts
            if "getdrama?" not in url:
                return {}
            attempts += 1
            info = {"drama": drama}
            if attempts == 1:
                info["episodes"] = {"episode": [{"sound_id": "85214", "need_pay": 1}]}
            elif attempts == 2:
                info["episodes"] = {"episode": [{"sound_id": "85214", "price": 0.0}]}
            return {"info": info}

        requester.request_json.side_effect = request_json
        with (
            patch.object(fetch_rank_data.requests, "get", side_effect=requests.Timeout("danmaku timed out")) as get,
            patch.object(fetch_rank_data.time, "sleep"),
            patch.object(fetch_rank_data, "save_json"),
            patch.object(fetch_rank_data, "now_iso", side_effect=lambda: capture_time if attempts == 1 else retry_time),
            patch("builtins.print"),
        ):
            fetch_rank_data.fetch_missevan_drama_details(
                requester, {"361"}, store, skip_danmaku=False, pending_ids=pending,
            )

        self.assertEqual(attempts, 1 + fetch_rank_data.DANMAKU_DRAMA_RETRY_ATTEMPTS)
        get.assert_called_once()
        self.assertEqual(pending, {"361"})
        self.assertIsNone(entry["danmaku_uid_count"])
        self.assertEqual(entry["PaidEpisodesCount"], 1)
        self.assertEqual(entry["_metric_fetched_at"]["PaidEpisodesCount"], capture_time)
        observed = fetch_rank_data._build_metric_payload(
            store, "missevan", "2026-12-10", retry_time
        )["dramas"]["361"]
        self.assertEqual(observed["PaidEpisodesCount"], 1)
        self.assertIsNone(observed["danmaku_uid_count"])

    def test_daily_missevan_retry_validates_returned_drama_and_catalog(self) -> None:
        drama = {"id": 361, "name": "作品", "catalog": 89, "view_count": 100}
        for invalid in ({"id": 999, "catalog": 89}, {"id": 361, "catalog": 123}):
            with self.subTest(invalid=invalid):
                store = self._store()
                pending = {"361"}
                detail_responses = iter(((drama, "85214"), ({**drama, **invalid}, "999"), (drama, "85214")))
                requester = Mock()

                def request_json(url):
                    if "getdrama?" not in url:
                        return {}
                    returned_drama, sound_id = next(detail_responses)
                    return {"info": {
                        "drama": returned_drama,
                        "episodes": {"episode": [{"sound_id": sound_id, "need_pay": 1}]},
                    }}

                requester.request_json.side_effect = request_json
                with (
                    patch.object(fetch_rank_data.requests, "get", side_effect=[
                        requests.Timeout("danmaku timed out"), Mock(text='<i><d p="0,0,0,0,0,0,u1"/></i>'),
                    ]) as get,
                    patch.object(fetch_rank_data.time, "sleep"),
                    patch.object(fetch_rank_data, "save_json"),
                    patch("builtins.print"),
                ):
                    fetch_rank_data.fetch_missevan_drama_details(
                        requester, {"361"}, store, skip_danmaku=False, pending_ids=pending,
                    )

                self.assertEqual([request.args[0] for request in get.call_args_list],
                                 ["https://www.missevan.com/sound/getdm?soundid=85214"] * 2)
                self.assertEqual(pending, set())
                self.assertEqual(store["missevan"]["dramas"]["361"]["danmaku_uid_count"], 1)

    def test_daily_missevan_sound_fallback_ignores_paid_episode_data(self) -> None:
        store = self._store()
        entry = {"name": "活跃作品", "PaidEpisodesCount": 5, "danmaku_uid_count": 20}
        store["missevan"]["dramas"]["361"] = entry
        requester = Mock()
        requester.request_json.side_effect = [
            RuntimeError("HTTP 403"),
            {"info": {
                "drama": {"id": 361, "view_count": 150},
                "episodes": {"episode": [
                    {"sound_id": 85214, "need_pay": 1},
                    {"sound_id": 85213, "need_pay": 0},
                    {"sound_id": 85212, "price": 10},
                ]},
            }},
        ]
        with (
            patch.object(fetch_rank_data, "_load_upstash_json", return_value={
                "361": {"dramaId": 361, "title": "活跃作品", "soundIds": ["85214", "85213", "85212"]},
            }),
            patch.object(fetch_rank_data, "now_iso", return_value="2026-12-10T12:00:00+00:00"),
            patch.object(fetch_rank_data, "save_json"),
            patch("builtins.print"),
        ):
            fetch_rank_data.fetch_missevan_drama_details(requester, {"361"}, store, skip_danmaku=False)

        self.assertEqual(requester.request_json.call_count, 2)
        self.assertEqual(entry["view_count"], 150)
        self.assertIsNone(entry["PaidEpisodesCount"])
        self.assertIsNone(entry["danmaku_uid_count"])
        observed = fetch_rank_data._build_metric_payload(
            store, "missevan", "2026-12-10", "2026-12-10T12:01:00+00:00"
        )["dramas"]["361"]
        self.assertIsNone(observed["PaidEpisodesCount"])
        self.assertIsNone(observed["danmaku_uid_count"])

    def test_daily_missevan_403_uses_saved_paid_ids_even_without_new_view_count(self) -> None:
        for fallback_count in (None, 150):
            with self.subTest(fallback_count=fallback_count):
                store = self._store()
                entry = {"name": "活跃作品", "view_count": 100}
                store["missevan"]["dramas"]["361"] = entry
                primary = "https://www.missevan.com/dramaapi/getdrama?drama_id=361"
                backup = "https://www.missevan.com/dramaapi/getdramabysound?sound_id=85213"
                forbidden = requests.Response()
                forbidden.status_code = 403
                requester = Mock()
                requester.request_json.side_effect = [
                    requests.HTTPError("403 Forbidden", response=forbidden),
                    {"info": {"drama": {"id": 361, "view_count": fallback_count},
                              "episodes": {"episode": [{"sound_id": "85213", "need_pay": 1}]}}},
                ]
                with (
                    patch.object(fetch_rank_data, "_load_upstash_json", return_value={
                        "361": {"dramaId": 361, "soundIds": ["85213"],
                                "paidSoundIds": ["85214", 85212, "85214"]},
                    }) as load_library,
                    patch("platform_sync.load_json", return_value=[361] if fallback_count is not None else []),
                    patch.object(fetch_rank_data.requests, "get", side_effect=[
                        Mock(text='<i><d p="0,0,0,0,0,0,u1"/></i>'),
                        Mock(text='<i><d p="0,0,0,0,0,0,u1"/><d p="0,0,0,0,0,0,u2"/></i>'),
                    ]) as get,
                    patch.object(fetch_rank_data.time, "sleep"),
                    patch.object(fetch_rank_data, "save_json"),
                    patch("builtins.print"),
                ):
                    pending = {"361"}
                    fetch_rank_data.fetch_missevan_drama_details(
                        requester, pending.copy(), store, skip_danmaku=False, pending_ids=pending,
                    )

                load_library.assert_called_once_with("missevan:info:v2")
                self.assertEqual(
                    [req.args[0] for req in requester.request_json.call_args_list],
                    [primary] if fallback_count is None else [primary, backup],
                )
                self.assertEqual(
                    [req.args[0] for req in get.call_args_list],
                    ["https://www.missevan.com/sound/getdm?soundid=85214",
                     "https://www.missevan.com/sound/getdm?soundid=85212"],
                )
                self.assertEqual(entry["view_count"], 100 if fallback_count is None else fallback_count)
                self.assertEqual("view_count" in entry["_metric_fetched_at"], fallback_count is not None)
                self.assertEqual(entry["PaidEpisodesCount"], 2)
                self.assertEqual(entry["danmaku_uid_count"], 2)
                self.assertEqual(pending, set())

    def test_missevan_requires_known_payment_status_for_every_episode(self) -> None:
        for episode, expected in (
            ({"sound_id": 85214, "need_pay": 0}, 0),
            ({"sound_id": 85214}, None),
            ({"sound_id": 85214, "price": 0}, None),
            ({"sound_id": 85214, "price": 0.0}, None),
            ({"sound_id": 85214, "price": 0.0, "need_pay": 0}, 0),
        ):
            with self.subTest(episode=episode):
                count = fetch_rank_data._missevan_paid_episode_count([episode])
                self.assertEqual(count, expected)

    def test_daily_missevan_does_not_fallback_for_drama_absent_from_active_library(self) -> None:
        store = self._store()
        requester = Mock()
        requester.request_json.side_effect = RuntimeError("HTTP 403")
        with (
            patch.object(fetch_rank_data, "_load_upstash_json", return_value={}),
            patch.object(fetch_rank_data, "save_json"),
            patch("builtins.print"),
        ):
            fetch_rank_data.fetch_missevan_drama_details(requester, {"361"}, store, skip_danmaku=True)

        requester.request_json.assert_called_once_with("https://www.missevan.com/dramaapi/getdrama?drama_id=361")

    def test_daily_missevan_rejects_empty_title_after_failed_fallback_but_logs_request_errors(self) -> None:
        store = self._store()
        ranks = store["missevan"]["ranks"]
        ranks["hot"] = {"items": ["361", "362", "363"]}
        dramas = store["missevan"]["dramas"]
        dramas.update({drama_id: {"name": "旧剧名", "view_count": 20} for drama_id in ("361", "362", "363")})
        primary = "https://www.missevan.com/dramaapi/getdrama?drama_id="
        backup = "https://www.missevan.com/dramaapi/getdramabysound?sound_id="

        def request(url):
            if url in (primary + "361", primary + "363"):
                return {"info": {"drama": {"id": int(url[-3:]), "name": ""}}}
            if url == backup + "101":
                return {"info": {
                    "drama": {"id": 361},
                    "episodes": {"episode": [{"sound_id": 101, "price": 0.0}]},
                }}
            if url == backup + "103":
                return {"info": {"drama": {"id": 363, "view_count": 33}}}
            raise RuntimeError("HTTP 403")

        requester = Mock()
        requester.request_json.side_effect = request
        active = {drama_id: {"soundIds": [str(index)], "title": "旧剧名"}
                  for index, drama_id in enumerate(("361", "362", "363"), 101)}
        pending = {"361", "362", "363"}
        with (
            patch.object(fetch_rank_data, "_load_upstash_json", return_value=active),
            patch("platform_sync.load_json", return_value=[361, 362, 363]),
            patch.object(fetch_rank_data, "save_json"),
            patch("builtins.print") as log,
        ):
            fetch_rank_data.fetch_missevan_drama_details(
                requester, pending.copy(), store, skip_danmaku=True, pending_ids=pending,
            )

        self.assertEqual(ranks["hot"]["items"], ["362", "363"])
        self.assertNotIn("361", dramas)
        self.assertEqual(dramas["362"]["view_count"], 20)
        self.assertEqual(dramas["363"]["view_count"], 33)
        self.assertEqual(pending, {"362"})
        self.assertIn("  [missevan] ERROR on 362: HTTP 403", [args[0] for args, _ in log.call_args_list])
        self.assertEqual(
            [args[0] for args, _ in requester.request_json.call_args_list],
            [primary + "361", backup + "101", primary + "362", backup + "102", primary + "363", backup + "103"],
        )

    def test_rejected_drama_is_removed_from_rank_before_later_418(self) -> None:
        store = self._store()
        store["missevan"]["ranks"] = {
            "new_daily": {"items": ["1", "2"]},
        }
        pending = {"1", "2"}
        with (
            patch.object(
                fetch_rank_data,
                "_fetch_one_missevan",
                side_effect=[fetch_rank_data.RejectedDramaRecord("non-target"), RuntimeError("HTTP_418")],
            ),
            patch.object(fetch_rank_data, "save_json"),
            patch("builtins.print"),
        ):
            with self.assertRaisesRegex(RuntimeError, "HTTP_418"):
                fetch_rank_data.fetch_missevan_drama_details(
                    Mock(),
                    {"1", "2"},
                    store,
                    skip_danmaku=False,
                    danmaku_ids={"1", "2"},
                    pending_ids=pending,
                )

        self.assertEqual(store["missevan"]["ranks"]["new_daily"]["items"], ["2"])
        self.assertEqual(pending, {"2"})

    def test_resume_with_pending_failures_keeps_checkpoint_and_skips_publish(self) -> None:
        store = self._store()
        invocation = fetch_rank_data.checkpoint_invocation(("missevan",), skip_danmaku=False, force=True)
        payload = fetch_rank_data.build_418_checkpoint(
            store,
            self._progress(missevan_pending=["2"]),
            invocation,
            resume_hours=3,
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            checkpoint_path = Path(temp_dir) / "checkpoint.json"
            fetch_rank_data.save_418_checkpoint_atomic(checkpoint_path, payload)

            with (
                patch.object(sys, "argv", ["fetch_rank_data.py", "--force", "--missevan-only", "--resume-418-hours", "3"]),
                patch.object(fetch_rank_data, "RANK_FETCH_418_CHECKPOINT_PATH", checkpoint_path),
                patch.object(fetch_rank_data, "fetch_missevan_drama_details"),
                patch.object(fetch_rank_data, "save_json"),
                patch.object(fetch_rank_data, "upload_rank_outputs") as upload,
                patch("builtins.print"),
            ):
                with self.assertRaisesRegex(RuntimeError, "recovery remains incomplete"):
                    fetch_rank_data.main()

            upload.assert_not_called()
            saved = json.loads(checkpoint_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["progress"]["missevan"]["pending_ids"], ["2"])

    def test_resume_skips_remote_and_rank_fetch_then_deletes_checkpoint_after_publish(self) -> None:
        store = self._store()
        invocation = fetch_rank_data.checkpoint_invocation(("missevan",), skip_danmaku=False, force=True)
        payload = fetch_rank_data.build_418_checkpoint(
            store,
            self._progress(missevan_pending=["2"]),
            invocation,
            resume_hours=3,
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            checkpoint_path = Path(temp_dir) / "checkpoint.json"
            fetch_rank_data.save_418_checkpoint_atomic(checkpoint_path, payload)

            def fake_details(_requester, ids, _store, **kwargs):
                self.assertEqual(ids, {"2"})
                kwargs["pending_ids"].clear()

            with (
                patch.object(sys, "argv", ["fetch_rank_data.py", "--force", "--missevan-only", "--resume-418-hours", "3"]),
                patch.object(fetch_rank_data, "RANK_FETCH_418_CHECKPOINT_PATH", checkpoint_path),
                patch.object(fetch_rank_data, "load_initial_rank_store", side_effect=AssertionError("remote must not load")),
                patch.object(fetch_rank_data, "fetch_missevan_ranks", side_effect=AssertionError("ranks must not refetch")),
                patch.object(fetch_rank_data, "fetch_missevan_drama_details", side_effect=fake_details),
                patch.object(fetch_rank_data, "filter_archived_dramas"),
                patch.object(fetch_rank_data, "lookup_cvs"),
                patch.object(fetch_rank_data, "save_json"),
                patch.object(fetch_rank_data, "upload_rank_outputs") as upload,
                patch("builtins.print"),
            ):
                fetch_rank_data.main()

            upload.assert_called_once()
            self.assertEqual(upload.call_args.args[1], ("missevan",))
            self.assertIn("updated_at", upload.call_args.args[0]["_meta"])
            self.assertFalse(checkpoint_path.exists())

    def test_418_resumes_danmaku_stage_and_preserves_the_original_paid_observation(self) -> None:
        for rate_limit_stage in ("initial_xml", "retry_detail", "legacy_checkpoint"):
            with self.subTest(rate_limit_stage=rate_limit_stage), tempfile.TemporaryDirectory() as temp_dir:
                checkpoint_path = Path(temp_dir) / "checkpoint.json"
                fake = FakeUpstash()
                store = self._store()
                requester = Mock()
                first_time = datetime.now(timezone.utc).replace(microsecond=0)
                first_stamp = first_time.isoformat()
                resumed_stamp = (first_time + timedelta(seconds=1)).isoformat()
                detail = {"id": 361, "name": "作品", "catalog": 89, "view_count": 100}
                valid_episodes = {"episode": [{"sound_id": "85214", "need_pay": 1}]}
                responses = [{"info": {"drama": detail, "episodes": valid_episodes}}]
                if rate_limit_stage != "initial_xml":
                    responses.append(RuntimeError("HTTP_418"))
                responses.extend([
                    {"info": {"drama": {**detail, "view_count": 200}}},
                    {"info": {"drama": detail, "episodes": valid_episodes}},
                ])
                details = iter(responses)

                def request_json(url):
                    if "getdrama?" not in url:
                        return {}
                    response = next(details)
                    if isinstance(response, Exception):
                        raise response
                    return response

                requester.request_json.side_effect = request_json
                limited = requests.Response()
                limited.status_code = 418
                xml = Mock(text='<i><d p="0,0,0,0,0,0,u1"/><d p="0,0,0,0,0,0,u2"/></i>')
                failure = limited if rate_limit_stage == "initial_xml" else requests.Timeout("danmaku timed out")
                with (
                    patch.object(sys, "argv", ["fetch_rank_data.py", "--force", "--missevan-only", "--resume-418-hours", "3"]),
                    patch.object(fetch_rank_data, "RANK_FETCH_418_CHECKPOINT_PATH", checkpoint_path),
                    patch.object(fetch_rank_data, "load_initial_rank_store", return_value=store) as load_initial,
                    patch.object(fetch_rank_data, "fetch_missevan_ranks", return_value=({"361"}, {"361"}, set())) as ranks,
                    patch.object(fetch_rank_data, "load_ongoing_drama_ids", return_value=set()),
                    patch.object(fetch_rank_data, "lookup_cvs"),
                    patch.object(fetch_rank_data, "configure_episode_detail_log"),
                    patch.object(fetch_rank_data, "MissevanRequester", return_value=requester),
                    patch.object(fetch_rank_data, "save_json"),
                    patch.object(fetch_rank_data, "upload_rank_outputs", wraps=fetch_rank_data.upload_rank_outputs) as publish,
                    patch.object(fetch_rank_data, "now_iso", return_value=first_stamp) as clock,
                    patch.object(fetch_rank_data, "upstash_request", side_effect=fake),
                    patch.object(fetch_rank_data.requests, "get", side_effect=[failure, xml]) as get,
                    patch.object(fetch_rank_data.time, "sleep"),
                    patch("builtins.print"),
                ):
                    with self.assertRaisesRegex(RuntimeError, "HTTP_418"):
                        fetch_rank_data.main()
                    checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
                    self.assertEqual(checkpoint["progress"]["missevan"]["danmaku_retry_ids"], ["361"])
                    saved = checkpoint["store"]["missevan"]["dramas"]["361"]
                    self.assertEqual(saved["PaidEpisodesCount"], 1)
                    self.assertEqual(saved["_metric_fetched_at"]["PaidEpisodesCount"], first_stamp)
                    if rate_limit_stage == "legacy_checkpoint":
                        checkpoint["progress"]["missevan"].pop("danmaku_retry_ids")
                        fetch_rank_data.save_418_checkpoint_atomic(checkpoint_path, checkpoint)

                    clock.return_value = resumed_stamp
                    fetch_rank_data.main()

                load_initial.assert_called_once()
                ranks.assert_called_once()
                self.assertEqual(get.call_count, 2)
                self.assertFalse(checkpoint_path.exists())
                publish.assert_called_once()
                published_entry = publish.call_args.args[0]["missevan"]["dramas"]["361"]
                self.assertEqual(published_entry["_metric_fetched_at"]["PaidEpisodesCount"], first_stamp)
                latest = json.loads(fake.strings["ranks:latest"])["missevan"]["dramas"]["361"]
                trend = json.loads(fake.hashes["ranks:trend:missevan:v2"]["361"])
                sample = trend["samples"][resumed_stamp[:10]]["metrics"]
                for published in (latest, sample):
                    self.assertEqual(published["PaidEpisodesCount"], 1)
                    self.assertEqual(published["danmaku_uid_count"], 2)
                    self.assertEqual(published["view_count"], 100)

    def test_successful_non_resume_run_discards_incompatible_checkpoint(self) -> None:
        store = self._store()
        invocation = fetch_rank_data.checkpoint_invocation(("missevan", "manbo"), skip_danmaku=False, force=True)
        payload = fetch_rank_data.build_418_checkpoint(
            store,
            self._progress(missevan_pending=["2"]),
            invocation,
            resume_hours=3,
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            checkpoint_path = Path(temp_dir) / "checkpoint.json"
            fetch_rank_data.save_418_checkpoint_atomic(checkpoint_path, payload)

            with (
                patch.object(sys, "argv", ["fetch_rank_data.py", "--force", "--missevan-only"]),
                patch.object(fetch_rank_data, "RANK_FETCH_418_CHECKPOINT_PATH", checkpoint_path),
                patch.object(fetch_rank_data, "load_initial_rank_store", return_value=store),
                patch.object(fetch_rank_data, "fetch_missevan_ranks", return_value=(set(), set(), set())),
                patch.object(fetch_rank_data, "load_ongoing_drama_ids", return_value=set()),
                patch.object(fetch_rank_data, "filter_archived_dramas"),
                patch.object(fetch_rank_data, "lookup_cvs"),
                patch.object(fetch_rank_data, "save_json"),
                patch.object(fetch_rank_data, "upload_rank_outputs") as upload,
                patch("builtins.print"),
            ):
                fetch_rank_data.main()

            upload.assert_called_once()
            self.assertFalse(checkpoint_path.exists())

    def test_archive_filter_failure_aborts_before_rank_publish(self) -> None:
        store = self._store()
        with tempfile.TemporaryDirectory() as temp_dir:
            checkpoint_path = Path(temp_dir) / "checkpoint.json"
            with (
                patch.object(sys, "argv", ["fetch_rank_data.py", "--force", "--missevan-only"]),
                patch.object(fetch_rank_data, "RANK_FETCH_418_CHECKPOINT_PATH", checkpoint_path),
                patch.object(fetch_rank_data, "load_initial_rank_store", return_value=store),
                patch.object(
                    fetch_rank_data,
                    "fetch_missevan_ranks",
                    return_value=(set(), set(), set()),
                ) as fetch_ranks,
                patch.object(fetch_rank_data, "load_ongoing_drama_ids", return_value=set()),
                patch.object(
                    fetch_rank_data,
                    "filter_archived_dramas",
                    side_effect=RuntimeError("archive unavailable"),
                ),
                patch.object(fetch_rank_data, "lookup_cvs") as lookup,
                patch.object(fetch_rank_data, "save_json"),
                patch.object(fetch_rank_data, "upload_rank_outputs") as upload,
                patch("builtins.print"),
            ):
                with self.assertRaisesRegex(RuntimeError, "archive unavailable"):
                    fetch_rank_data.main()

            lookup.assert_not_called()
            fetch_ranks.assert_not_called()
            upload.assert_not_called()

    def test_normal_refresh_excludes_archived_ids_before_detail_fetch(self) -> None:
        store = self._store()
        captured_detail_ids: list[set[str]] = []

        def fake_details(_requester, ids, _store, **kwargs):
            captured_detail_ids.append(set(ids))
            kwargs["pending_ids"].clear()

        with tempfile.TemporaryDirectory() as temp_dir:
            checkpoint_path = Path(temp_dir) / "checkpoint.json"
            with (
                patch.object(sys, "argv", ["fetch_rank_data.py", "--force", "--missevan-only"]),
                patch.object(fetch_rank_data, "RANK_FETCH_418_CHECKPOINT_PATH", checkpoint_path),
                patch.object(fetch_rank_data, "load_initial_rank_store", return_value=store),
                patch.object(
                    fetch_rank_data,
                    "load_archived_drama_ids",
                    return_value={"missevan": {"2"}, "manbo": set()},
                ),
                patch.object(
                    fetch_rank_data,
                    "fetch_missevan_ranks",
                    return_value=({"1", "2"}, {"1", "2"}, set()),
                ),
                patch.object(fetch_rank_data, "load_ongoing_drama_ids", return_value=set()),
                patch.object(fetch_rank_data, "fetch_missevan_drama_details", side_effect=fake_details),
                patch.object(fetch_rank_data, "lookup_cvs"),
                patch.object(fetch_rank_data, "save_json"),
                patch.object(fetch_rank_data, "upload_rank_outputs"),
                patch("builtins.print"),
            ):
                fetch_rank_data.main()

        self.assertEqual(captured_detail_ids, [{"1"}])

    def test_successful_only_danmaku_run_discards_checkpoint(self) -> None:
        store = self._store()
        invocation = fetch_rank_data.checkpoint_invocation(("missevan", "manbo"), skip_danmaku=False, force=True)
        payload = fetch_rank_data.build_418_checkpoint(
            store,
            self._progress(missevan_pending=["2"]),
            invocation,
            resume_hours=3,
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            checkpoint_path = Path(temp_dir) / "checkpoint.json"
            fetch_rank_data.save_418_checkpoint_atomic(checkpoint_path, payload)

            with (
                patch.object(sys, "argv", ["fetch_rank_data.py", "--only-danmaku", "--force"]),
                patch.object(fetch_rank_data, "RANK_FETCH_418_CHECKPOINT_PATH", checkpoint_path),
                patch.object(fetch_rank_data, "load_initial_rank_store", return_value=store),
                patch.object(fetch_rank_data, "only_danmaku_mode"),
                patch.object(fetch_rank_data, "save_json"),
                patch.object(fetch_rank_data, "upload_rank_outputs") as upload,
                patch("builtins.print"),
            ):
                fetch_rank_data.main()

            upload.assert_called_once()
            self.assertEqual(upload.call_args.args, (store, ("missevan", "manbo")))
            self.assertFalse(upload.call_args.kwargs["include_rank_samples"])
            self.assertFalse(upload.call_args.kwargs["include_peak_trend"])
            self.assertFalse(checkpoint_path.exists())

    def test_noop_null_danmaku_repair_keeps_checkpoint(self) -> None:
        invocation = fetch_rank_data.checkpoint_invocation(("missevan", "manbo"), skip_danmaku=False, force=True)
        payload = fetch_rank_data.build_418_checkpoint(
            self._store(),
            self._progress(missevan_pending=["2"]),
            invocation,
            resume_hours=3,
        )
        results = {
            "missevan": {"targets": [], "repaired": {}, "failed": []},
            "manbo": {"targets": ["m1"], "repaired": {}, "failed": ["m1"]},
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            checkpoint_path = Path(temp_dir) / "checkpoint.json"
            fetch_rank_data.save_418_checkpoint_atomic(checkpoint_path, payload)
            with (
                patch.object(sys, "argv", ["fetch_rank_data.py", "--repair-null-danmaku"]),
                patch.object(fetch_rank_data, "RANK_FETCH_418_CHECKPOINT_PATH", checkpoint_path),
                patch.object(fetch_rank_data, "repair_null_danmaku_mode", return_value=results),
                patch("builtins.print"),
            ):
                with self.assertRaises(SystemExit) as exc:
                    fetch_rank_data.main()
                self.assertEqual(exc.exception.code, 1)

            self.assertTrue(checkpoint_path.exists())

    def test_successful_null_danmaku_repair_discards_checkpoint(self) -> None:
        invocation = fetch_rank_data.checkpoint_invocation(("missevan", "manbo"), skip_danmaku=False, force=True)
        payload = fetch_rank_data.build_418_checkpoint(
            self._store(),
            self._progress(missevan_pending=["2"]),
            invocation,
            resume_hours=3,
        )
        results = {
            "missevan": {"targets": ["2"], "repaired": {"2": 7}, "failed": []},
            "manbo": {"targets": [], "repaired": {}, "failed": []},
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            checkpoint_path = Path(temp_dir) / "checkpoint.json"
            fetch_rank_data.save_418_checkpoint_atomic(checkpoint_path, payload)
            with (
                patch.object(sys, "argv", ["fetch_rank_data.py", "--repair-null-danmaku"]),
                patch.object(fetch_rank_data, "RANK_FETCH_418_CHECKPOINT_PATH", checkpoint_path),
                patch.object(fetch_rank_data, "repair_null_danmaku_mode", return_value=results),
                patch("builtins.print"),
            ):
                fetch_rank_data.main()

            self.assertFalse(checkpoint_path.exists())

    def test_publish_failure_keeps_checkpoint_with_empty_pending(self) -> None:
        store = self._store()
        invocation = fetch_rank_data.checkpoint_invocation(("missevan",), skip_danmaku=False, force=True)
        payload = fetch_rank_data.build_418_checkpoint(
            store,
            self._progress(missevan_pending=["2"]),
            invocation,
            resume_hours=3,
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            checkpoint_path = Path(temp_dir) / "checkpoint.json"
            fetch_rank_data.save_418_checkpoint_atomic(checkpoint_path, payload)

            def fake_details(_requester, _ids, _store, **kwargs):
                kwargs["pending_ids"].clear()

            with (
                patch.object(sys, "argv", ["fetch_rank_data.py", "--force", "--missevan-only", "--resume-418-hours", "3"]),
                patch.object(fetch_rank_data, "RANK_FETCH_418_CHECKPOINT_PATH", checkpoint_path),
                patch.object(fetch_rank_data, "fetch_missevan_drama_details", side_effect=fake_details),
                patch.object(fetch_rank_data, "filter_archived_dramas"),
                patch.object(fetch_rank_data, "lookup_cvs"),
                patch.object(fetch_rank_data, "save_json"),
                patch.object(fetch_rank_data, "upload_rank_outputs", side_effect=RuntimeError("publish failed")),
                patch("builtins.print"),
            ):
                with self.assertRaisesRegex(RuntimeError, "publish failed"):
                    fetch_rank_data.main()

            saved = json.loads(checkpoint_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["progress"]["missevan"]["pending_ids"], [])


class RankFullStoreKeyTests(unittest.TestCase):
    def test_upload_rank_outputs_applies_final_archive_filter(self) -> None:
        store = {
            "_meta": {},
            "missevan": {
                "dramas": {"100": {"name": "已归档"}, "101": {"name": "保留"}},
                "ranks": {
                    "hot": {
                        "items": [
                            {"dramaId": "100"},
                            {"dramaId": "101"},
                        ]
                    }
                },
            },
            "manbo": {"dramas": {}, "ranks": {}},
        }
        with (
            patch.object(fetch_rank_data, "upload_missevan_peak_trend"),
            patch.object(fetch_rank_data, "upload_rank_trend_snapshot"),
            patch.object(fetch_rank_data, "upload_full_ranks") as upload_latest,
        ):
            fetch_rank_data.upload_rank_outputs(
                store,
                ("missevan",),
                archived_by_platform={"missevan": {"100"}, "manbo": set()},
            )

        self.assertNotIn("100", store["missevan"]["dramas"])
        self.assertEqual(
            store["missevan"]["ranks"]["hot"]["items"],
            [{"dramaId": "101"}],
        )
        upload_latest.assert_called_once_with(store)

    def test_upload_full_ranks_writes_latest_key_only(self) -> None:
        store = {"_meta": {"updated_at": "2026-05-08T00:33:19+00:00"}}
        remote: dict[str, str] = {"ranks:meta": "{}"}

        def fake_request(command):
            if command[0] == "GET":
                return remote.get(command[1])
            if command[:2] == ["EVAL", fetch_rank_data.publish_rank_string.__globals__["RANK_STRING_PUBLISH_SCRIPT"]]:
                remote[command[3]] = command[5]
                remote[command[4]] = command[6]
                return 1
            raise AssertionError(command)

        with (
            patch.object(fetch_rank_data, "upstash_request", side_effect=fake_request) as request,
            patch("builtins.print"),
        ):
            fetch_rank_data.upload_full_ranks(store)

        command = next(
            call.args[0]
            for call in request.call_args_list
            if call.args[0][0] == "EVAL"
        )
        self.assertEqual(command[0], "EVAL")
        self.assertEqual(command[3:5], ["ranks:latest", "ranks:meta"])
        self.assertEqual(json.loads(command[5]), store)

    def test_upload_full_ranks_does_not_publish_internal_metric_fetch_markers(self) -> None:
        store = {
            "_meta": {"_metric_capture_started_at": "2026-09-29T00:00:00+00:00"},
            "missevan": {
                "ranks": {},
                "dramas": {
                    "1": {
                        "name": "猫耳",
                        "view_count": 10,
                        "_metric_fetched_at": {"view_count": "2026-09-29T00:00:00+00:00"},
                    }
                },
            }
        }
        with patch.object(fetch_rank_data, "publish_rank_string") as publish, patch("builtins.print"):
            fetch_rank_data.upload_full_ranks(store)

        uploaded = publish.call_args.args[1]
        self.assertNotIn("_metric_capture_started_at", uploaded["_meta"])
        self.assertNotIn("_metric_fetched_at", uploaded["missevan"]["dramas"]["1"])
        self.assertIn("_metric_fetched_at", store["missevan"]["dramas"]["1"])

    def test_load_remote_full_ranks_reads_latest_key_only(self) -> None:
        payload = {"_meta": {"updated_at": "2026-05-08T00:33:19+00:00"}}

        with patch.object(fetch_rank_data, "upstash_request", return_value=json.dumps(payload)) as request:
            self.assertEqual(fetch_rank_data.load_remote_full_ranks(), payload)

        request.assert_called_once_with(["GET", "ranks:latest"])

    def test_load_initial_rank_store_prefers_complete_latest_snapshot(self) -> None:
        remote = {
            "_meta": {"updated_at": "2026-05-08T00:33:19+00:00"},
            "missevan": {"ranks": {"new_daily": {}}, "dramas": {"1": {"name": "猫耳"}}},
            "manbo": {"ranks": {"hot": {}}, "dramas": {"2": {"name": "漫播"}}},
        }

        with (
            patch.object(fetch_rank_data, "load_remote_full_ranks", return_value=remote) as load_remote,
            patch.object(fetch_rank_data, "load_json", side_effect=AssertionError("local fallback should not load")),
            patch("builtins.print"),
        ):
            loaded = fetch_rank_data.load_initial_rank_store()

        load_remote.assert_called_once_with()
        self.assertEqual(loaded["missevan"]["dramas"]["1"]["name"], "猫耳")
        self.assertEqual(loaded["manbo"]["dramas"]["2"]["name"], "漫播")

    def test_upload_rank_outputs_writes_only_aggregates_and_latest(self) -> None:
        store = {
            "_meta": {"updated_at": "2026-05-16T00:00:00+00:00"},
            "missevan": {
                "ranks": {"new_daily": {"name": "新品日榜", "items": [{"dramaId": "1"}]}},
                "dramas": {"1": {"name": "猫耳", "view_count": 10}},
            },
            "manbo": {"ranks": {}, "dramas": {}},
        }
        with (
            patch.object(fetch_rank_data, "now_iso", return_value="2026-05-16T00:00:00+00:00"),
            patch.object(fetch_rank_data, "upload_missevan_peak_trend") as peak,
            patch.object(fetch_rank_data, "upload_rank_trend_snapshot") as trend,
            patch.object(fetch_rank_data, "upload_full_ranks") as latest,
            patch("builtins.print"),
        ):
            result = fetch_rank_data.upload_rank_outputs(
                store,
                ("missevan",),
                archived_by_platform={"missevan": set(), "manbo": set()},
            )

        peak.assert_called_once()
        trend.assert_called_once()
        latest.assert_called_once_with(store)
        self.assertEqual(result, store)

    def test_upload_rank_outputs_can_publish_metrics_without_cached_rank_samples(self) -> None:
        store = {
            "missevan": {
                "ranks": {"popular_weekly": {"items": [{"dramaId": "1"}]}, "peak": {"items": []}},
                "dramas": {"1": {"name": "猫耳", "danmaku_uid_count": 5}},
            },
            "manbo": {"ranks": {}, "dramas": {}},
        }
        with (
            patch.object(fetch_rank_data, "now_iso", return_value="2026-05-16T00:00:00+00:00"),
            patch.object(fetch_rank_data, "upload_missevan_peak_trend") as peak,
            patch.object(fetch_rank_data, "upload_rank_trend_snapshot") as trend,
            patch.object(fetch_rank_data, "upload_full_ranks"),
            patch("builtins.print"),
        ):
            fetch_rank_data.upload_rank_outputs(
                store,
                ("missevan",),
                include_rank_samples=False,
                include_peak_trend=False,
                archived_by_platform={},
            )

        peak.assert_not_called()
        self.assertEqual(trend.call_args.args[3]["ranks"], {})
        self.assertFalse(trend.call_args.kwargs["rank_sample_captured"])


class SeriesInfoStoreTests(unittest.TestCase):
    def test_load_series_info_reads_remote_key_first(self) -> None:
        payload = {"series-1": {"platform": "猫耳", "dramaIds": ["100"]}}

        with patch.object(fetch_rank_data, "upstash_request", return_value=json.dumps(payload)) as request:
            self.assertEqual(fetch_rank_data.load_series_info(), payload)

        request.assert_called_once_with(["GET", "drama:series-info:v1"])

    def test_load_series_info_falls_back_to_local_backup(self) -> None:
        fallback = {"series-2": {"platform": "猫耳", "dramaIds": ["200"]}}

        with (
            patch.object(fetch_rank_data, "upstash_request", side_effect=RuntimeError("upstash down")),
            patch.object(fetch_rank_data, "load_json", return_value=fallback) as load_json,
            patch("builtins.print"),
        ):
            self.assertEqual(fetch_rank_data.load_series_info(), fallback)

        load_json.assert_called_once_with(fetch_rank_data.SERIES_INFO_PATH, {})


class RankTrendPayloadTests(unittest.TestCase):
    def _metrics_payload(self, date: str, *, generated_at: str = "2026-05-16T00:00:00+00:00") -> dict:
        return {
            "version": 1,
            "date": date,
            "platform": "missevan",
            "generated_at": generated_at,
            "dramas": {
                "93038": {
                    "name": "一屋暗灯 全一季",
                    "view_count": 123,
                    "danmaku_uid_count": 45,
                    "subscription_num": 67,
                    "cover": "cover-a",
                    "maincvs": ["甲", "乙"],
                    "catalogName": "广播剧",
                    "payStatus": "付费",
                    "createTime": "2026-01-01",
                    "updated_at": "2026-05-16T12:00:00+00:00",
                },
                "10000": {
                    "name": "只在指标里",
                    "view_count": 10,
                },
            },
        }

    def _list_payload(self, date: str, *, generated_at: str = "2026-05-16T00:00:00+00:00") -> dict:
        return {
            "version": 1,
            "date": date,
            "platform": "missevan",
            "generated_at": generated_at,
            "ranks": {
                "new_daily": {
                    "name": "新品日榜",
                    "items": [
                        {"drama_id": "93038", "position": 3},
                        {"drama_id": "missing-metric", "position": 4},
                    ],
                },
                "popular_weekly": {
                    "name": "人气周榜",
                    "items": [
                        {"dramaId": "93038", "position": 8},
                    ],
                },
                "peak": {
                    "name": "巅峰榜",
                    "items": [
                        {"drama_id": "93038", "position": 1},
                    ],
                },
            },
        }

    def test_daily_snapshot_nulls_cached_metrics_without_a_successful_fetch_today(self) -> None:
        store = {
            "missevan": {
                "ranks": {},
                "dramas": {
                    "93038": {
                        "name": "一屋暗灯",
                        "view_count": 200,
                        "danmaku_uid_count": 45,
                        "reward_num": 8,
                        "_metric_fetched_at": {
                            "view_count": "2026-09-29T02:00:00+00:00",
                            "danmaku_uid_count": "2026-09-28T02:00:00+00:00",
                        },
                    }
                },
            }
        }
        payloads = fetch_rank_data.build_rank_snapshot_payloads(
            store,
            platforms=("missevan",),
            history_date="2026-09-29",
            generated_at="2026-09-29T03:00:00+00:00",
        )

        metrics = payloads["missevan"]["metrics"]["dramas"]["93038"]
        self.assertEqual(metrics["view_count"], 200)
        self.assertIsNone(metrics["danmaku_uid_count"])
        self.assertIsNone(metrics["reward_num"])
        self.assertIsNone(metrics["subscription_num"])

        trend = fetch_rank_data.build_rank_trend_payload(
            None,
            "missevan",
            "2026-09-29",
            payloads["missevan"]["metrics"],
            payloads["missevan"]["list"],
            generated_at="2026-09-29T03:00:00+00:00",
        )
        sample_metrics = trend["dramas"]["93038"]["samples"]["2026-09-29"]["metrics"]
        self.assertEqual(sample_metrics["view_count"], 200)
        self.assertIsNone(sample_metrics["danmaku_uid_count"])
        self.assertIsNone(sample_metrics["reward_num"])

    def test_detail_fetched_before_utc_midnight_is_valid_for_same_run_published_after_midnight(self) -> None:
        store = {
            "_meta": {"_metric_capture_started_at": "2026-09-29T23:00:00+00:00"},
            "manbo": {
                "ranks": {},
                "dramas": {
                    "1": {
                        "view_count": 1409207,
                        "pay_count": 3389,
                        "_metric_fetched_at": {
                            "view_count": "2026-09-29T23:52:22+00:00",
                            "pay_count": "2026-09-28T23:52:22+00:00",
                        },
                    }
                },
            },
        }

        metrics = fetch_rank_data._build_metric_payload(
            store,
            "manbo",
            "2026-09-30",
            "2026-09-30T00:47:14+00:00",
        )["dramas"]["1"]

        self.assertEqual(metrics["view_count"], 1409207)
        self.assertIsNone(metrics["pay_count"])

    def test_build_rank_trend_payload_merges_metrics_and_rank_badges(self) -> None:
        payload = fetch_rank_data.build_rank_trend_payload(
            None,
            "missevan",
            "2026-05-16",
            self._metrics_payload("2026-05-16"),
            self._list_payload("2026-05-16"),
            generated_at="2026-05-16T00:00:00+00:00",
            pruned_dates=(),
        )

        self.assertEqual(payload["platform"], "missevan")
        self.assertEqual(payload["dates"], ["2026-05-16"])
        drama = payload["dramas"]["93038"]
        self.assertEqual(drama["id"], "93038")
        self.assertEqual(drama["name"], "一屋暗灯 全一季")
        self.assertEqual(drama["cover"], "cover-a")
        self.assertEqual(drama["maincvs"], ["甲", "乙"])
        self.assertEqual(drama["catalogName"], "广播剧")
        self.assertEqual(drama["payStatus"], "付费")
        self.assertEqual(drama["createTime"], "2026-01-01")
        self.assertEqual(drama["updated_at"], "2026-05-16T12:00:00+00:00")
        sample = drama["samples"]["2026-05-16"]
        self.assertEqual(sample["metrics"]["view_count"], 123)
        self.assertEqual(sample["metrics"]["danmaku_uid_count"], 45)
        self.assertEqual(
            sample["ranks"],
            [
                {"key": "new_daily", "name": "新品日榜", "position": 3},
                {"key": "popular_weekly", "name": "人气周榜", "position": 8},
            ],
        )
        self.assertNotIn("missing-metric", payload["dramas"])

    def test_build_rank_trend_payload_keeps_metrics_when_list_missing(self) -> None:
        payload = fetch_rank_data.build_rank_trend_payload(
            None,
            "missevan",
            "2026-05-16",
            self._metrics_payload("2026-05-16"),
            None,
            generated_at="2026-05-16T00:00:00+00:00",
            pruned_dates=(),
        )

        sample = payload["dramas"]["93038"]["samples"]["2026-05-16"]
        self.assertEqual(sample["ranks"], [])
        self.assertEqual(sample["metrics"]["subscription_num"], 67)

    def test_build_rank_trend_payload_skips_only_unranked_all_null_new_sample(self) -> None:
        history_date = "2026-05-16"
        old_date = "2026-05-15"
        current = {
            "platform": "missevan",
            "dates": [old_date],
            "dramas": {
                "blank": {
                    "id": "blank",
                    "name": "历史剧",
                    "samples": {old_date: {"metrics": {"view_count": 10}, "ranks": []}},
                },
            },
        }
        metrics = {
            "generated_at": f"{history_date}T12:00:00+00:00",
            "dramas": {
                "blank": {"name": "历史剧", "view_count": None, "danmaku_uid_count": None},
                "zero": {"name": "零值剧", "danmaku_uid_count": 0},
                "ranked": {"name": "榜单剧", "view_count": None, "danmaku_uid_count": None},
                "only-danmaku": {"name": "弹幕剧", "danmaku_uid_count": 0},
            },
        }
        list_payload = {
            "ranks": {"new_daily": {"name": "新品日榜", "items": [{"drama_id": "ranked"}]}},
        }

        payload = fetch_rank_data.build_rank_trend_payload(
            current,
            "missevan",
            history_date,
            metrics,
            list_payload,
            generated_at=f"{history_date}T12:00:00+00:00",
        )

        self.assertEqual(payload["dramas"]["blank"]["samples"], current["dramas"]["blank"]["samples"])
        self.assertNotIn(history_date, payload["dramas"]["blank"]["samples"])
        self.assertEqual(payload["dramas"]["zero"]["samples"][history_date]["metrics"]["danmaku_uid_count"], 0)
        self.assertEqual(payload["dramas"]["ranked"]["samples"][history_date]["ranks"][0]["key"], "new_daily")

        only_danmaku = fetch_rank_data.build_rank_trend_payload(
            None,
            "missevan",
            history_date,
            {"dramas": {"only-danmaku": {"danmaku_uid_count": 0}}},
            {"ranks": {}},
            generated_at=f"{history_date}T12:00:00+00:00",
            rank_sample_captured=False,
        )
        self.assertIsNone(only_danmaku["dramas"]["only-danmaku"]["samples"][history_date]["ranks"])
        self.assertEqual(only_danmaku["dramas"]["only-danmaku"]["samples"][history_date]["metrics"]["danmaku_uid_count"], 0)

    def test_build_rank_trend_payload_prunes_old_dates_and_empty_dramas(self) -> None:
        current = {
            "version": 1,
            "platform": "missevan",
            "updated_at": "2026-05-15T00:00:00+00:00",
            "dates": ["2026-05-14", "2026-05-15"],
            "dramas": {
                "93038": {
                    "id": "93038",
                    "name": "一屋暗灯 全一季",
                    "samples": {"2026-05-14": {"metrics": {"view_count": 1}, "ranks": []}},
                },
                "old-only": {
                    "id": "old-only",
                    "name": "旧剧",
                    "samples": {"2026-05-14": {"metrics": {"view_count": 2}, "ranks": []}},
                },
            },
        }

        payload = fetch_rank_data.build_rank_trend_payload(
            current,
            "missevan",
            "2026-05-16",
            self._metrics_payload("2026-05-16"),
            self._list_payload("2026-05-16"),
            generated_at="2026-05-16T00:00:00+00:00",
            pruned_dates=("2026-05-14",),
        )

        self.assertEqual(payload["dates"], ["2026-05-16"])
        self.assertNotIn("old-only", payload["dramas"])
        self.assertNotIn("2026-05-14", payload["dramas"]["93038"]["samples"])

    def test_build_rank_trend_payload_updates_top_level_metadata_from_new_sample(self) -> None:
        current = {
            "version": 1,
            "platform": "missevan",
            "updated_at": "2026-05-15T00:00:00+00:00",
            "dates": ["2026-05-15"],
            "dramas": {
                "93038": {
                    "id": "93038",
                    "name": "旧名",
                    "cover": "old-cover",
                    "maincvs": ["旧CV"],
                    "catalogName": "旧分类",
                    "payStatus": "旧付费状态",
                    "createTime": "2025-01-01",
                    "updated_at": "2026-05-15T08:00:00+00:00",
                    "samples": {"2026-05-15": {"metrics": {"view_count": 100}, "ranks": []}},
                }
            },
        }

        payload = fetch_rank_data.build_rank_trend_payload(
            current,
            "missevan",
            "2026-05-16",
            self._metrics_payload("2026-05-16"),
            self._list_payload("2026-05-16"),
            generated_at="2026-05-16T00:00:00+00:00",
            pruned_dates=(),
        )

        drama = payload["dramas"]["93038"]
        self.assertEqual(drama["name"], "一屋暗灯 全一季")
        self.assertEqual(drama["cover"], "cover-a")
        self.assertEqual(drama["maincvs"], ["甲", "乙"])
        self.assertEqual(drama["catalogName"], "广播剧")
        self.assertEqual(drama["payStatus"], "付费")
        self.assertEqual(drama["createTime"], "2026-01-01")
        self.assertEqual(drama["updated_at"], "2026-05-16T12:00:00+00:00")
        self.assertIn("2026-05-15", drama["samples"])
        self.assertIn("2026-05-16", drama["samples"])

    def test_build_rank_trend_payload_retains_latest_ninety_dates(self) -> None:
        old_dates = [f"2026-{month:02d}-{day:02d}" for month in range(1, 4) for day in range(1, 32)][:90]
        current = {
            "version": 1,
            "platform": "missevan",
            "dates": old_dates,
            "dramas": {
                "93038": {
                    "id": "93038",
                    "name": "一屋暗灯 全一季",
                    "samples": {
                        date: {"metrics": {"view_count": index}, "ranks": []}
                        for index, date in enumerate(old_dates)
                    },
                }
            },
        }

        payload = fetch_rank_data.build_rank_trend_payload(
            current,
            "missevan",
            "2026-04-01",
            self._metrics_payload("2026-04-01"),
            self._list_payload("2026-04-01"),
            generated_at="2026-04-01T00:00:00+00:00",
        )

        self.assertEqual(len(payload["dates"]), 90)
        self.assertNotIn(old_dates[0], payload["dates"])
        self.assertIn("2026-04-01", payload["dates"])
        self.assertNotIn(old_dates[0], payload["dramas"]["93038"]["samples"])

    def test_build_peak_trend_payload_retains_latest_ninety_dates(self) -> None:
        old_dates = [f"2026-{month:02d}-{day:02d}" for month in range(1, 4) for day in range(1, 32)][:90]
        current = {
            "version": 1,
            "platform": "missevan",
            "rank": "peak",
            "dates": old_dates,
            "series": {
                "系列剧": {
                    "name": "系列剧",
                    "samples": {
                        date: {"view_count": index, "position": 1}
                        for index, date in enumerate(old_dates)
                    },
                }
            },
        }
        store = {
            "missevan": {
                "ranks": {
                    "peak": {
                        "items": [{"name": "系列剧", "dramaIds": ["1"], "view_count": 999}],
                    }
                }
            }
        }

        payload = fetch_rank_data.build_missevan_peak_trend_payload(
            current,
            store,
            "2026-04-01",
            "2026-04-01T00:00:00+00:00",
            pruned_dates=(),
        )

        self.assertEqual(len(payload["dates"]), 90)
        self.assertNotIn(old_dates[0], payload["dates"])
        self.assertIn("2026-04-01", payload["dates"])
        self.assertNotIn(old_dates[0], payload["series"]["系列剧"]["samples"])

    def test_build_peak_trend_payload_nulls_cached_rank_when_not_fetched_today(self) -> None:
        payload = fetch_rank_data.build_missevan_peak_trend_payload(
            {
                "dates": ["2026-09-28"],
                "series": {
                    "系列剧": {
                        "name": "系列剧",
                        "samples": {"2026-09-28": {"view_count": 855745, "position": 1}},
                    }
                },
            },
            {
                "missevan": {
                    "ranks": {
                        "peak": {
                            "fetched_at": "2026-09-28T02:00:00+00:00",
                            "items": [{"name": "系列剧", "view_count": 855745}],
                        }
                    }
                }
            },
            "2026-09-29",
            "2026-09-29T02:00:00+00:00",
            pruned_dates=(),
        )

        self.assertEqual(payload["series"]["系列剧"]["samples"]["2026-09-29"], {
            "view_count": None,
            "position": None,
            "fetched_at": None,
        })


class RankTrendBackfillTests(unittest.TestCase):
    def test_peak_backfill_matches_publication_across_utc_midnight(self) -> None:
        generated_at = "2026-09-30T00:47:00+00:00"
        for fetched_at, expected_names in (
            ("2026-09-29T23:20:00+00:00", {"系列剧"}),
            ("2026-09-29T22:20:00+00:00", set()),
            ("2026-09-30T01:00:00+00:00", set()),
        ):
            with self.subTest(fetched_at=fetched_at):
                store = {
                    "_meta": {
                        "_metric_capture_started_at": "2026-09-29T23:00:00+00:00",
                        "updated_at": generated_at,
                    },
                    "missevan": {
                        "ranks": {"peak": {
                            "fetched_at": fetched_at,
                            "items": [{"name": "系列剧", "view_count": 123}],
                        }},
                        "dramas": {},
                    },
                }
                normal = fetch_rank_data.build_missevan_peak_trend_payload(
                    None, store, "2026-09-30", generated_at, pruned_dates=(),
                )
                with patch.object(fetch_rank_data, "publish_rank_string") as upload, patch("builtins.print"):
                    fetch_rank_data.upload_full_ranks(store)
                latest = upload.call_args.args[1]
                self.assertNotIn("_metric_capture_started_at", latest["_meta"])
                with (
                    patch.object(fetch_rank_data, "_load_upstash_json", return_value=latest),
                    patch.object(fetch_rank_data, "load_archived_drama_ids", return_value={}),
                    patch.object(fetch_rank_data, "publish_peak_trend_v2") as publish,
                ):
                    history_date = fetch_rank_data.backfill_missevan_peak_trend_from_latest()
                self.assertEqual(history_date, "2026-09-30")
                self.assertEqual(set(normal["series"]), expected_names)
                self.assertEqual(publish.call_args.args[0], normal)

    def test_history_date_from_store_meta_uses_utc(self) -> None:
        for timestamp, expected_date in (
            ("2026-09-29T23:30:00+00:00", "2026-09-29"),
            ("2026-09-30T07:30:00+08:00", "2026-09-29"),
            ("2026-09-29T23:30:00-04:00", "2026-09-30"),
            ("2026-09-29T23:30:00", "2026-09-29"),
        ):
            with self.subTest(timestamp=timestamp):
                self.assertEqual(
                    fetch_rank_data._history_date_from_store_meta({"_meta": {"updated_at": timestamp}}),
                    (expected_date, timestamp),
                )

    def test_peak_backfill_keeps_capture_when_local_timestamp_is_next_day(self) -> None:
        latest = {
            "_meta": {"updated_at": "2026-09-30T07:30:00+08:00"},
            "missevan": {
                "ranks": {
                    "peak": {
                        "fetched_at": "2026-09-29T23:20:00+00:00",
                        "items": [{"name": "系列剧", "view_count": 123}],
                    }
                },
                "dramas": {},
            },
        }
        with (
            patch.object(fetch_rank_data, "_load_upstash_json", return_value=latest),
            patch.object(fetch_rank_data, "load_archived_drama_ids", return_value={}),
            patch.object(fetch_rank_data, "publish_peak_trend_v2") as publish,
        ):
            history_date = fetch_rank_data.backfill_missevan_peak_trend_from_latest()

        self.assertEqual(history_date, "2026-09-29")
        payload = publish.call_args.args[0]
        self.assertEqual(payload["dates"], ["2026-09-29"])
        self.assertEqual(
            payload["series"]["系列剧"]["samples"]["2026-09-29"],
            {"view_count": 123, "position": 1, "fetched_at": "2026-09-29T23:20:00+00:00"},
        )

    def test_upload_rank_trend_snapshot_publishes_only_v2(self) -> None:
        with patch.object(fetch_rank_data, "publish_trend_v2_best_effort") as publish:
            payload = fetch_rank_data.upload_rank_trend_snapshot(
                "missevan",
                "2026-05-16",
                {"dramas": {"93038": {"name": "一屋暗灯", "view_count": 123}}},
                {"ranks": {}},
                generated_at="2026-05-16T00:00:00+00:00",
            )

        publish.assert_called_once()
        self.assertEqual(payload["platform"], "missevan")

    def test_upload_rank_outputs_fails_when_trend_read_fails(self) -> None:
        store = {
            "_meta": {"updated_at": "2026-05-16T00:00:00+00:00"},
            "missevan": {"ranks": {}, "dramas": {}},
            "manbo": {
                "ranks": {"popular_daily": {"name": "人气日榜", "items": [{"dramaId": "93038"}]}},
                "dramas": {"93038": {"name": "一屋暗灯 全一季", "view_count": 123}},
            },
        }
        with (
            patch.object(fetch_rank_data, "now_iso", return_value="2026-05-16T00:00:00+00:00"),
            patch.object(fetch_rank_data, "upload_rank_trend_snapshot", side_effect=RuntimeError("v2 trend unavailable")),
            patch.object(fetch_rank_data, "upload_full_ranks") as upload_latest,
            patch("builtins.print"),
        ):
            with self.assertRaisesRegex(RuntimeError, "v2 trend unavailable"):
                fetch_rank_data.upload_rank_outputs(
                    store,
                    ("manbo",),
                    archived_by_platform={"missevan": set(), "manbo": set()},
                )

        upload_latest.assert_not_called()


class MissevanRankLimitTests(unittest.TestCase):
    def test_popular_and_bestseller_fetch_50_but_only_top_30_need_danmaku(self) -> None:
        requested_urls: list[str] = []

        class FakeRequester:
            def request_json(self, url: str) -> dict:
                requested_urls.append(url)
                if "/x/rank/peak-details" in url:
                    return {"data": {"data": []}}
                query = parse_qs(urlparse(url).query)
                prefix = f"{query['type'][0]}-{query['sub_type'][0]}"
                return {"info": {"data": [{"id": f"{prefix}-{idx}"} for idx in range(1, 61)]}}

        store = {"missevan": {"ranks": {}, "dramas": {}}}
        with patch.object(fetch_rank_data, "load_series_info", return_value={}), patch("builtins.print"):
            all_ids, danmaku_ids, deferred_ids = fetch_rank_data.fetch_missevan_ranks(FakeRequester(), store)

        self.assertEqual(len(store["missevan"]["ranks"]["new_daily"]["items"]), 30)
        self.assertEqual(len(store["missevan"]["ranks"]["new_weekly"]["items"]), 30)
        for key in ("popular_weekly", "popular_monthly", "bestseller_weekly", "bestseller_monthly"):
            self.assertEqual(len(store["missevan"]["ranks"][key]["items"]), 50)
        standard_urls = [url for url in requested_urls if "/rank/details" in url]
        self.assertEqual([parse_qs(urlparse(url).query)["page_size"][0] for url in standard_urls], ["30", "30", "50", "50", "50", "50"])
        self.assertEqual(len(all_ids), 260)
        self.assertEqual(len(danmaku_ids), 180)
        self.assertEqual(len(deferred_ids), 80)
        self.assertIn("2-2-30", danmaku_ids)
        self.assertNotIn("2-2-31", danmaku_ids)
        self.assertIn("2-2-31", deferred_ids)

    def test_danmaku_cutoff_uses_original_api_position(self) -> None:
        class FakeRequester:
            def request_json(self, url: str) -> dict:
                if "/x/rank/peak-details" in url:
                    return {"data": {"data": []}}
                rows = [{"name": "missing id"}]
                rows.extend({"id": str(idx)} for idx in range(2, 51))
                return {"info": {"data": rows}}

        store = {"missevan": {"ranks": {}, "dramas": {}}}
        only_popular_weekly = {"popular_weekly": (2, 2, "人气周榜", 50, 30)}
        with (
            patch.object(fetch_rank_data, "MISSEVAN_RANKS", only_popular_weekly),
            patch.object(fetch_rank_data, "load_series_info", return_value={}),
            patch("builtins.print"),
        ):
            _all_ids, danmaku_ids, deferred_ids = fetch_rank_data.fetch_missevan_ranks(FakeRequester(), store)

        self.assertIn("30", danmaku_ids)
        self.assertNotIn("31", danmaku_ids)
        self.assertIn("31", deferred_ids)

    def test_top_30_and_ongoing_membership_override_deferred_membership(self) -> None:
        eligible, deferred = fetch_rank_data.classify_missevan_danmaku_ids(
            {"top", "overlap"},
            {"overlap", "ongoing", "bottom"},
            {"ongoing"},
        )

        self.assertEqual(eligible, {"top", "overlap", "ongoing"})
        self.assertEqual(deferred, {"bottom"})

    def test_marker_is_terminal_but_promotion_forces_detail_refresh(self) -> None:
        store = {
            "missevan": {
                "dramas": {
                    "bottom": {"danmaku_uid_count": 99, "fetched_at": "fresh"},
                    "promoted": {
                        "danmaku_uid_count": fetch_rank_data.MISSEVAN_DANMAKU_NOT_REQUIRED,
                        "fetched_at": "fresh",
                    },
                    "cached": {"danmaku_uid_count": 20, "fetched_at": "fresh"},
                }
            }
        }
        fetch_rank_data.apply_missevan_danmaku_not_required(store, {"bottom"})

        bottom = store["missevan"]["dramas"]["bottom"]
        self.assertEqual(bottom["danmaku_uid_count"], fetch_rank_data.MISSEVAN_DANMAKU_NOT_REQUIRED)
        self.assertFalse(fetch_rank_data.should_refresh_only_danmaku_entry(bottom, force=True))
        self.assertFalse(fetch_rank_data._entry_has_empty_danmaku(bottom))

        with patch.object(fetch_rank_data, "is_stale", return_value=False):
            selected, skipped = fetch_rank_data.select_missevan_detail_ids(
                {"promoted", "cached"},
                store["missevan"]["dramas"],
                {"promoted", "cached"},
                force=False,
            )

        self.assertEqual(selected, {"promoted"})
        self.assertEqual(skipped, 1)

    def test_not_required_marker_becomes_explicit_null_in_daily_trend(self) -> None:
        marker = fetch_rank_data.MISSEVAN_DANMAKU_NOT_REQUIRED
        store = {
            "missevan": {
                "ranks": {"popular_weekly": {"name": "人气周榜", "items": ["bottom"]}},
                "dramas": {"bottom": {"name": "第31名", "danmaku_uid_count": marker}},
            }
        }
        generated_at = "2026-07-16T00:00:00+00:00"
        metrics = fetch_rank_data._build_metric_payload(store, "missevan", "2026-07-16", generated_at)
        lists = fetch_rank_data._build_rank_list_payload(store, "missevan", "2026-07-16", generated_at)
        trend = fetch_rank_data.build_rank_trend_payload(
            None,
            "missevan",
            "2026-07-16",
            metrics,
            lists,
            generated_at=generated_at,
        )

        self.assertIsNone(metrics["dramas"]["bottom"]["danmaku_uid_count"])
        self.assertIsNone(trend["dramas"]["bottom"]["samples"]["2026-07-16"]["metrics"]["danmaku_uid_count"])
        self.assertIn("view_count", trend["dramas"]["bottom"]["samples"]["2026-07-16"]["metrics"])
        self.assertIsNone(trend["dramas"]["bottom"]["samples"]["2026-07-16"]["metrics"]["view_count"])

    def test_skip_danmaku_run_reapplies_marker_before_publish(self) -> None:
        marker = fetch_rank_data.MISSEVAN_DANMAKU_NOT_REQUIRED
        store = {
            "_meta": {},
            "missevan": {
                "ranks": {},
                "dramas": {"bottom": {"name": "第31名", "danmaku_uid_count": 99}},
            },
            "manbo": {"ranks": {}, "dramas": {}},
        }

        def fake_details(_requester, _ids, target_store, **_kwargs) -> None:
            target_store["missevan"]["dramas"]["bottom"]["danmaku_uid_count"] = None

        with (
            patch.object(sys, "argv", ["fetch_rank_data.py", "--missevan-only", "--skip-danmaku", "--force"]),
            patch.object(fetch_rank_data, "load_initial_rank_store", return_value=store),
            patch.object(fetch_rank_data, "MissevanRequester"),
            patch.object(fetch_rank_data, "fetch_missevan_ranks", return_value=({"bottom"}, set(), {"bottom"})),
            patch.object(fetch_rank_data, "load_ongoing_drama_ids", return_value=set()),
            patch.object(fetch_rank_data, "fetch_missevan_drama_details", side_effect=fake_details),
            patch.object(
                fetch_rank_data,
                "filter_archived_dramas",
                return_value={"missevan": set(), "manbo": set()},
            ),
            patch.object(fetch_rank_data, "lookup_cvs"),
            patch.object(fetch_rank_data, "save_json"),
            patch.object(fetch_rank_data, "upload_rank_outputs") as upload,
            patch("builtins.print"),
        ):
            fetch_rank_data.main()

        self.assertEqual(store["missevan"]["dramas"]["bottom"]["danmaku_uid_count"], marker)
        upload.assert_called_once_with(
            store,
            ("missevan",),
            archived_by_platform={"missevan": set(), "manbo": set()},
        )

    def test_null_repair_ignores_marker_in_latest_and_trend(self) -> None:
        marker = fetch_rank_data.MISSEVAN_DANMAKU_NOT_REQUIRED
        responses = {
            "ranks:latest": {
                "missevan": {"ranks": {}, "dramas": {"bottom": {"danmaku_uid_count": marker}}},
                "manbo": {"ranks": {}, "dramas": {}},
            },
            "ranks:trend:missevan": {
                "dates": ["2026-07-16"],
                "dramas": {
                    "bottom": {
                        "samples": {
                            "2026-07-16": {"metrics": {"danmaku_uid_count": marker}, "ranks": []}
                        }
                    }
                },
            },
        }

        with (
            patch.object(
                fetch_rank_data,
                "_load_upstash_json_strict",
                side_effect=lambda key: responses[key],
            ),
            patch.object(
                fetch_rank_data,
                "_load_normal_trend_v2_strict",
                return_value=responses["ranks:trend:missevan"],
            ),
            patch.object(
                fetch_rank_data,
                "load_archived_drama_ids",
                return_value={"missevan": set(), "manbo": set()},
            ),
        ):
            targets, sources, _payloads = fetch_rank_data.collect_null_danmaku_ids_from_layers(
                "missevan",
                "2026-07-16",
                all_null_danmaku=True,
            )

        self.assertEqual(targets, set())
        self.assertEqual(sources, {})

    def test_failed_promoted_missevan_drama_is_published_as_missing_and_selected_for_repair(self) -> None:
        for outcome in ("xml_timeout", "missing_episodes", "unknown_payment", "fallback_view_only"):
            with self.subTest(outcome=outcome):
                self._assert_failed_promoted_missevan_drama_is_repairable(outcome)

    def _assert_failed_promoted_missevan_drama_is_repairable(self, outcome: str) -> None:
        marker = fetch_rank_data.MISSEVAN_DANMAKU_NOT_REQUIRED
        timestamp = "2026-12-10T12:00:00+00:00"
        date = timestamp[:10]
        promoted, deferred = "361", "362"
        rank_ids = [promoted, *(str(drama_id) for drama_id in range(1000, 1029)), deferred]
        store = {
            "missevan": {
                "ranks": {"popular_weekly": {"items": rank_ids}},
                "dramas": {drama_id: {"danmaku_uid_count": marker} for drama_id in (promoted, deferred)},
            },
        }
        fake = FakeUpstash()
        fake.strings["ongoing:missevan"] = json.dumps({"records": {}})
        fake.strings["missevan:info:v2"] = json.dumps({promoted: {"title": "作品", "soundIds": ["85214"]}})
        upstash_v2.publish_normal_trend_v2("missevan", {
            "dates": [date],
            "dramas": {drama_id: {"samples": {date: {"metrics": {"danmaku_uid_count": marker}}}}
                       for drama_id in (promoted, deferred)},
        }, upstash=fake)

        promoted_requests = []

        def request_json(url):
            if "getdrama?" not in url:
                if outcome == "fallback_view_only" and url.endswith("sound_id=85214"):
                    return {"info": {"drama": {"id": int(promoted), "view_count": 123}}}
                return {}
            drama_id = url.rsplit("=", 1)[1]
            info = {
                "drama": {"id": int(drama_id), "name": "作品 " + drama_id, "catalog": 89, "view_count": 100},
                "episodes": {"episode": [{"sound_id": "85214" if drama_id == promoted else "85213", "need_pay": 1}]},
            }
            if drama_id == promoted:
                promoted_requests.append(url)
                if outcome == "fallback_view_only":
                    raise requests.HTTPError("HTTP 403")
                if outcome == "missing_episodes":
                    info.pop("episodes")
                elif outcome == "unknown_payment":
                    info["episodes"]["episode"] = [{"sound_id": "85214", "price": 0.0}]
            return {"info": info}

        requester = Mock()
        requester.request_json.side_effect = request_json
        with (
            tempfile.TemporaryDirectory() as temp_dir,
            patch.object(sys, "argv", ["fetch_rank_data.py", "--missevan-only", "--force"]),
            patch.object(fetch_rank_data, "RANK_FETCH_418_CHECKPOINT_PATH", Path(temp_dir) / "checkpoint.json"),
            patch.object(fetch_rank_data, "load_initial_rank_store", return_value=store),
            patch.object(fetch_rank_data, "fetch_missevan_ranks", return_value=({promoted, deferred}, {promoted}, {deferred})),
            patch.object(fetch_rank_data, "load_archived_drama_ids", return_value={}),
            patch.object(fetch_rank_data, "lookup_cvs"),
            patch.object(fetch_rank_data, "configure_episode_detail_log"),
            patch.object(fetch_rank_data, "MissevanRequester", return_value=requester),
            patch("platform_sync.load_json", return_value=[int(promoted)]),
            patch.object(fetch_rank_data, "save_json"),
            patch.object(fetch_rank_data, "now_iso", return_value=timestamp),
            patch.object(fetch_rank_data, "upstash_request", side_effect=fake),
            patch.object(fetch_rank_data.requests, "get", side_effect=requests.Timeout("弹幕超时")) as request_danmaku,
            patch.object(fetch_rank_data.time, "sleep"),
            patch("builtins.print"),
        ):
            fetch_rank_data.main()
            targets, sources, _ = fetch_rank_data.collect_null_danmaku_ids_from_layers("missevan", date)

        xml_attempts = 1 + fetch_rank_data.DANMAKU_DRAMA_RETRY_ATTEMPTS if outcome == "xml_timeout" else 0
        self.assertEqual(len(promoted_requests), xml_attempts or 1)
        self.assertEqual(
            [request.args[0] for request in request_danmaku.call_args_list],
            ["https://www.missevan.com/sound/getdm?soundid=85214"] * xml_attempts,
        )
        latest = json.loads(fake.strings["ranks:latest"])["missevan"]["dramas"]
        self.assertIsNone(latest[promoted]["danmaku_uid_count"])
        self.assertEqual(latest[deferred]["danmaku_uid_count"], marker)
        self.assertEqual(latest[promoted]["view_count"], 123 if outcome == "fallback_view_only" else 100)
        trend = fake.hashes["ranks:trend:missevan:v2"]
        promoted_sample = json.loads(trend[promoted])["samples"][date]
        deferred_sample = json.loads(trend[deferred])["samples"][date]
        self.assertIsNone(promoted_sample["metrics"]["danmaku_uid_count"])
        self.assertTrue(promoted_sample["danmaku_uid_unavailable"])
        self.assertNotIn("danmaku_uid_unavailable", deferred_sample)
        self.assertEqual(targets, {promoted})
        self.assertEqual(set(sources[promoted]), {"latest", "trend"})

    def test_only_danmaku_missing_episodes_preserves_published_paid_observation(self) -> None:
        previous_time = "2026-12-10T11:00:00+00:00"
        timestamp = "2026-12-10T12:00:00+00:00"
        date = timestamp[:10]
        entry = {"view_count": 100, "PaidEpisodesCount": 7, "danmaku_uid_count": 42,
                 "_metric_fetched_at": {"PaidEpisodesCount": previous_time}}
        store = {"missevan": {"ranks": {}, "dramas": {"361": entry}}}
        fake = FakeUpstash()
        upstash_v2.publish_normal_trend_v2("missevan", {
            "dates": [date],
            "dramas": {"361": {"samples": {date: {
                "metrics": {"view_count": 100, "PaidEpisodesCount": 7, "danmaku_uid_count": 42},
            }}}},
        }, upstash=fake)
        requester = Mock()
        requester.request_json.return_value = {"info": {"drama": {"id": 361, "name": "作品"}}}
        with (
            tempfile.TemporaryDirectory() as temp_dir,
            patch.object(sys, "argv", ["fetch_rank_data.py", "--missevan-only", "--only-danmaku", "--force"]),
            patch.object(fetch_rank_data, "RANK_FETCH_418_CHECKPOINT_PATH", Path(temp_dir) / "checkpoint.json"),
            patch.object(fetch_rank_data, "load_initial_rank_store", return_value=store),
            patch.object(fetch_rank_data, "load_archived_drama_ids", return_value={}),
            patch.object(fetch_rank_data, "configure_episode_detail_log"),
            patch.object(fetch_rank_data, "MissevanRequester", return_value=requester),
            patch.object(fetch_rank_data, "save_json"),
            patch.object(fetch_rank_data, "now_iso", return_value=timestamp),
            patch.object(fetch_rank_data, "upstash_request", side_effect=fake),
            patch.object(fetch_rank_data.requests, "get") as request_danmaku,
            patch("builtins.print"),
        ):
            fetch_rank_data.main()

        self.assertEqual(requester.request_json.call_count, 1 + fetch_rank_data.DANMAKU_DRAMA_RETRY_ATTEMPTS)
        request_danmaku.assert_not_called()
        latest = json.loads(fake.strings["ranks:latest"])["missevan"]["dramas"]["361"]
        sample = json.loads(fake.hashes["ranks:trend:missevan:v2"]["361"])["samples"][date]
        for metrics in (latest, sample["metrics"]):
            self.assertEqual(metrics["view_count"], 100)
            self.assertEqual(metrics["PaidEpisodesCount"], 7)
            self.assertIsNone(metrics["danmaku_uid_count"])
        self.assertEqual(entry["_metric_fetched_at"]["PaidEpisodesCount"], previous_time)
        self.assertTrue(sample["danmaku_uid_unavailable"])


class RankTrendCliTests(unittest.TestCase):
    def test_history_backfill_cli_is_removed(self) -> None:
        with patch.object(sys, "argv", ["fetch_rank_data.py", "--backfill-rank-trends-from-history"]):
            with self.assertRaises(SystemExit):
                fetch_rank_data.main()

    def test_repair_date_cli_is_removed(self) -> None:
        with patch.object(sys, "argv", ["fetch_rank_data.py", "--repair-null-danmaku", "--date", "2026-05-28"]):
            with self.assertRaises(SystemExit):
                fetch_rank_data.main()

    def test_refresh_cli_fails_when_rank_upload_fails(self) -> None:
        store = {
            "_meta": {},
            "missevan": {"ranks": {}, "dramas": {}},
            "manbo": {"ranks": {}, "dramas": {}},
        }

        with (
            patch.object(sys, "argv", ["fetch_rank_data.py", "--force", "--missevan-only"]),
            patch.object(fetch_rank_data, "load_initial_rank_store", return_value=store),
            patch.object(fetch_rank_data, "MissevanRequester"),
            patch.object(fetch_rank_data, "fetch_missevan_ranks", return_value=(set(), set(), set())),
            patch.object(fetch_rank_data, "load_ongoing_drama_ids", return_value=set()),
            patch.object(fetch_rank_data, "filter_archived_dramas"),
            patch.object(fetch_rank_data, "lookup_cvs"),
            patch.object(fetch_rank_data, "save_json"),
            patch.object(fetch_rank_data, "upload_rank_outputs", side_effect=RuntimeError("publish failed")),
            patch("builtins.print"),
        ):
            with self.assertRaisesRegex(RuntimeError, "publish failed"):
                fetch_rank_data.main()

    def test_only_danmaku_cli_fails_when_rank_upload_fails(self) -> None:
        store = {
            "_meta": {},
            "missevan": {"ranks": {}, "dramas": {}},
            "manbo": {"ranks": {}, "dramas": {}},
        }

        with (
            patch.object(sys, "argv", ["fetch_rank_data.py", "--only-danmaku", "--missevan-only"]),
            patch.object(fetch_rank_data, "load_initial_rank_store", return_value=store),
            patch.object(fetch_rank_data, "load_archived_drama_ids", return_value={"missevan": set(), "manbo": set()}),
            patch.object(fetch_rank_data, "only_danmaku_mode"),
            patch.object(fetch_rank_data, "save_json"),
            patch.object(fetch_rank_data, "upload_rank_outputs", side_effect=RuntimeError("publish failed")),
            patch("builtins.print"),
        ):
            with self.assertRaisesRegex(RuntimeError, "publish failed"):
                fetch_rank_data.main()

    def test_repair_all_option_requires_repair_mode(self) -> None:
        with patch.object(sys, "argv", ["fetch_rank_data.py", "--repair-all-null-danmaku"]):
            with self.assertRaises(SystemExit) as exc:
                fetch_rank_data.main()
        self.assertEqual(exc.exception.code, 2)

    def test_partial_repair_failure_exits_nonzero_and_keeps_checkpoint(self) -> None:
        results = {
            "missevan": {"targets": ["ok"], "repaired": {"ok": 4}, "failed": []},
            "manbo": {"targets": ["bad"], "repaired": {}, "failed": ["bad"]},
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            checkpoint_path = Path(temp_dir) / "checkpoint.json"
            checkpoint_path.write_text("checkpoint", encoding="utf-8")
            with (
                patch.object(sys, "argv", ["fetch_rank_data.py", "--repair-null-danmaku"]),
                patch.object(fetch_rank_data, "RANK_FETCH_418_CHECKPOINT_PATH", checkpoint_path),
                patch.object(fetch_rank_data, "repair_null_danmaku_mode", return_value=results),
                patch.object(fetch_rank_data, "clear_418_checkpoint_after_publish") as clear_checkpoint,
                patch("builtins.print") as print_log,
            ):
                with self.assertRaises(SystemExit) as exc:
                    fetch_rank_data.main()

            self.assertEqual(exc.exception.code, 1)
            self.assertTrue(checkpoint_path.exists())
            clear_checkpoint.assert_not_called()
            printed = "\n".join(str(call.args[0]) for call in print_log.call_args_list)
            self.assertIn("[error] repair summary manbo", printed)
            self.assertIn("one or more danmaku repairs failed", printed)

    def test_dry_run_does_not_exit_nonzero_for_failed_result(self) -> None:
        results = {"manbo": {"targets": ["bad"], "repaired": {}, "failed": ["bad"]}}
        with (
            patch.object(sys, "argv", ["fetch_rank_data.py", "--repair-null-danmaku", "--dry-run"]),
            patch.object(fetch_rank_data, "repair_null_danmaku_mode", return_value=results) as repair,
            patch.object(fetch_rank_data, "clear_418_checkpoint_after_publish") as clear_checkpoint,
            patch("builtins.print"),
        ):
            fetch_rank_data.main()

        self.assertTrue(repair.call_args.kwargs["dry_run"])
        clear_checkpoint.assert_not_called()


class NullDanmakuRepairTests(unittest.TestCase):
    def test_latest_not_required_marker_excludes_trend_null_or_missing_metric(self) -> None:
        latest = {
            "missevan": {
                "ranks": {"popular_weekly": {"items": ["eligible"]}},
                "dramas": {
                    "bottom": {"danmaku_uid_count": fetch_rank_data.MISSEVAN_DANMAKU_NOT_REQUIRED},
                    "eligible": {"danmaku_uid_count": 0},
                },
            },
        }
        for metrics in ({"danmaku_uid_count": None}, {}):
            with self.subTest(metrics=metrics):
                trend = {
                    "dates": ["2026-09-29"],
                    "dramas": {
                        drama_id: {"samples": {"2026-09-29": {"metrics": metrics, "ranks": []}}}
                        for drama_id in ("bottom", "eligible", "trend-only")
                    },
                }
                with (
                    patch.object(
                        fetch_rank_data,
                        "_load_upstash_json_strict",
                        side_effect=lambda key: {
                            "ongoing:missevan": {"records": {"trend-only": {"dramaId": "trend-only"}}},
                        }.get(key, latest),
                    ),
                    patch.object(fetch_rank_data, "_load_normal_trend_v2_strict", return_value=trend),
                ):
                    targets, sources, _payloads = fetch_rank_data.collect_null_danmaku_ids_from_layers(
                        "missevan", "2026-09-29",
                    )

                self.assertEqual(targets, {"eligible", "trend-only"})
                self.assertEqual(sources, {"eligible": ["trend"], "trend-only": ["trend"]})
                self.assertEqual(
                    latest["missevan"]["dramas"]["bottom"]["danmaku_uid_count"],
                    fetch_rank_data.MISSEVAN_DANMAKU_NOT_REQUIRED,
                )

    def setUp(self) -> None:
        archive_patcher = patch.object(
            fetch_rank_data,
            "load_archived_drama_ids",
            return_value={"missevan": set(), "manbo": set()},
        )
        self.archive_loader = archive_patcher.start()
        self.addCleanup(archive_patcher.stop)

    def test_resolve_repair_history_date_prefers_latest_trend_date(self) -> None:
        with (
            patch.object(
                fetch_rank_data,
                "_load_normal_trend_v2_strict",
                return_value={"dates": ["2026-05-27", "2026-05-28"]},
            ) as load,
            patch.object(fetch_rank_data, "_load_upstash_json", side_effect=AssertionError("latest fallback not needed")),
        ):
            result = fetch_rank_data.resolve_repair_history_date("missevan")

        self.assertEqual(result, "2026-05-28")
        load.assert_called_once_with("missevan")

    def test_collect_repair_ids_excludes_archived_dramas(self) -> None:
        self.archive_loader.return_value = {"missevan": {"100"}, "manbo": set()}
        latest = {
            "missevan": {
                "ranks": {"hot": {"items": [{"dramaId": "100"}, {"dramaId": "101"}]}},
                "dramas": {
                    "100": {"danmaku_uid_count": None},
                    "101": {"danmaku_uid_count": None},
                },
            },
            "manbo": {"ranks": {}, "dramas": {}},
        }
        trend = {
            "dates": ["2026-05-28"],
            "dramas": {
                drama_id: {
                    "samples": {
                        "2026-05-28": {"metrics": {"danmaku_uid_count": None}}
                    }
                }
                for drama_id in ("100", "101")
            },
        }
        with (
            patch.object(fetch_rank_data, "_load_upstash_json_strict", return_value=latest),
            patch.object(fetch_rank_data, "_load_normal_trend_v2_strict", return_value=trend),
        ):
            targets, _sources, payloads = fetch_rank_data.collect_null_danmaku_ids_from_layers(
                "missevan",
                "2026-05-28",
                all_null_danmaku=True,
            )

        self.assertEqual(targets, {"101"})
        self.assertNotIn("100", payloads["latest"]["missevan"]["dramas"])

    def test_repair_scope_defaults_to_current_targets_and_full_scope_is_explicit(self) -> None:
        history_date = "2026-10-02"
        old_date = "2026-07-01"
        rank_ids = [f"rank-{position}" for position in range(1, 32)]
        latest_template = {
            "_meta": {"updated_at": f"{history_date}T03:00:00+00:00"},
            "missevan": {
                "ranks": {"popular_weekly": {"items": rank_ids}},
                "dramas": {
                    "rank-1": {"name": "榜内", "danmaku_uid_count": None},
                    "rank-31": {"name": "限额外", "danmaku_uid_count": None},
                    "ongoing-only": {"name": "连载", "danmaku_uid_count": None},
                    "cache-only": {"name": "历史缓存", "danmaku_uid_count": 44},
                    "not-required": {
                        "name": "无需抓取",
                        "danmaku_uid_count": fetch_rank_data.MISSEVAN_DANMAKU_NOT_REQUIRED,
                    },
                    "archived": {"name": "已归档", "danmaku_uid_count": None},
                },
            },
            "manbo": {"ranks": {}, "dramas": {}},
        }
        trend = {
            "dates": [old_date, history_date],
            "dramas": {
                drama_id: {
                    "samples": {
                        history_date: {"metrics": {"danmaku_uid_count": None}, "ranks": []},
                    }
                }
                for drama_id in (
                    "rank-1", "rank-31", "ongoing-only", "cache-only", "not-required", "archived",
                )
            },
        }
        trend["dramas"]["cache-only"]["samples"][old_date] = {
            "metrics": {"danmaku_uid_count": 44},
            "ranks": [],
        }
        ongoing = {"records": {"ongoing-only": {"dramaId": "ongoing-only"}}}
        self.archive_loader.return_value = {"missevan": {"archived"}, "manbo": set()}

        def load_strict(key: str) -> object:
            if key == "ranks:latest":
                return json.loads(json.dumps(latest_template))
            if key == "ongoing:missevan":
                return ongoing
            raise AssertionError(f"unexpected strict read: {key}")

        with (
            patch.object(fetch_rank_data, "_load_upstash_json_strict", side_effect=load_strict),
            patch.object(fetch_rank_data, "_load_normal_trend_v2_strict", return_value=trend),
        ):
            current_targets, current_sources, _ = fetch_rank_data.collect_null_danmaku_ids_from_layers(
                "missevan", history_date,
            )

        self.assertEqual(current_targets, {"rank-1", "ongoing-only"})
        self.assertEqual(set(current_sources), current_targets)

        with (
            patch.object(fetch_rank_data, "_load_upstash_json_strict", side_effect=load_strict),
            patch.object(fetch_rank_data, "_load_normal_trend_v2_strict", return_value=trend),
        ):
            all_targets, _sources, _ = fetch_rank_data.collect_null_danmaku_ids_from_layers(
                "missevan", history_date, all_null_danmaku=True,
            )

        self.assertEqual(all_targets, {"rank-1", "rank-31", "ongoing-only", "cache-only"})

    def test_default_repair_scope_fails_when_required_remote_scope_data_is_missing(self) -> None:
        latest = {"missevan": {"ranks": {}, "dramas": {}}}
        with (
            patch.object(fetch_rank_data, "_load_upstash_json_strict", return_value=latest),
            patch.object(fetch_rank_data, "_load_normal_trend_v2_strict", return_value={"dates": [], "dramas": {}}),
        ):
            with self.assertRaisesRegex(RuntimeError, "Required ongoing data.*ongoing:missevan"):
                fetch_rank_data.collect_null_danmaku_ids_from_layers("missevan", "2026-10-02")

        with (
            patch.object(
                fetch_rank_data,
                "_load_upstash_json_strict",
                side_effect=lambda key: latest if key == "ranks:latest" else {"records": {}},
            ),
            patch.object(fetch_rank_data, "_load_normal_trend_v2_strict", return_value={"dates": [], "dramas": {}}),
        ):
            with self.assertRaisesRegex(RuntimeError, "Required Missevan standard rank data"):
                fetch_rank_data.collect_null_danmaku_ids_from_layers(
                    "missevan", "2026-10-02",
                )

    def test_default_manbo_scope_uses_non_peak_ranks_and_ongoing(self) -> None:
        history_date = "2026-10-02"
        latest = {
            "manbo": {
                "ranks": {
                    "hot": {"items": [{"dramaId": "hot"}]},
                    "peak": {"items": [{"dramaId": "peak-only"}, {"dramaId": "peak-ongoing"}]},
                },
                "dramas": {
                    "hot": {"danmaku_uid_count": None},
                    "peak-only": {"danmaku_uid_count": None},
                    "peak-ongoing": {"danmaku_uid_count": None},
                    "cache-only": {"danmaku_uid_count": None},
                },
            },
            "missevan": {"ranks": {}, "dramas": {}},
        }
        trend = {
            "dates": [history_date],
            "dramas": {
                drama_id: {
                    "samples": {history_date: {"metrics": {"danmaku_uid_count": None}, "ranks": []}}
                }
                for drama_id in ("hot", "peak-only", "peak-ongoing", "cache-only")
            },
        }
        ongoing = {"records": {"peak-ongoing": {"dramaId": "peak-ongoing"}}}
        with (
            patch.object(
                fetch_rank_data,
                "_load_upstash_json_strict",
                side_effect=lambda key: latest if key == "ranks:latest" else ongoing,
            ),
            patch.object(fetch_rank_data, "_load_normal_trend_v2_strict", return_value=trend),
        ):
            targets, sources, _payloads = fetch_rank_data.collect_null_danmaku_ids_from_layers(
                "manbo", history_date,
            )

        self.assertEqual(targets, {"hot", "peak-ongoing"})
        self.assertEqual(sources["peak-ongoing"], ["latest", "trend"])

    def test_resolve_repair_history_date_falls_back_to_latest_timestamp(self) -> None:
        latest = {"_meta": {"updated_at": "2026-05-28T23:30:00+00:00"}}
        with (
            patch.object(fetch_rank_data, "_load_normal_trend_v2_strict", return_value={"dates": []}),
            patch.object(fetch_rank_data, "_load_upstash_json_strict", return_value=latest) as load_latest,
        ):
            result = fetch_rank_data.resolve_repair_history_date("manbo")

        self.assertEqual(result, fetch_rank_data._history_date_from_store_meta(latest)[0])
        load_latest.assert_called_once_with("ranks:latest")

    def test_collect_repair_ids_reads_latest_and_trend_only(self) -> None:
        responses = {
            "ranks:latest": {
                "_meta": {"updated_at": "2026-05-28T00:00:00+00:00"},
                "missevan": {
                    "ranks": {},
                    "dramas": {"latest-null": {"name": "latest", "danmaku_uid_count": None}},
                },
                "manbo": {"ranks": {}, "dramas": {}},
            },
            "ranks:trend:missevan": {
                "dates": ["2026-05-28"],
                "dramas": {
                    "trend-null": {
                        "name": "trend",
                        "samples": {"2026-05-28": {"metrics": {"danmaku_uid_count": None}, "ranks": []}},
                    }
                },
            },
        }

        with (
            patch.object(
                fetch_rank_data,
                "_load_upstash_json_strict",
                side_effect=lambda key: responses.get(key, {"records": {}}),
            ) as load,
            patch.object(
                fetch_rank_data,
                "_load_normal_trend_v2_strict",
                return_value=responses["ranks:trend:missevan"],
            ),
        ):
            targets, sources, _payloads = fetch_rank_data.collect_null_danmaku_ids_from_layers(
                "missevan",
                "2026-05-28",
                all_null_danmaku=True,
            )

        self.assertEqual(targets, {"latest-null", "trend-null"})
        self.assertEqual(sources, {"latest-null": ["latest"], "trend-null": ["trend"]})
        self.assertEqual(
            [call.args[0] for call in load.call_args_list],
            ["ranks:latest"],
        )

    def test_write_repaired_layers_updates_latest_and_trend_only(self) -> None:
        payloads = {
            "latest": {
                "_meta": {"updated_at": "old"},
                "missevan": {"ranks": {}, "dramas": {"1": {"name": "剧", "danmaku_uid_count": None}}},
                "manbo": {"ranks": {}, "dramas": {}},
            },
            "trend": {
                "version": 1,
                "platform": "missevan",
                "dates": ["2026-05-28"],
                "dramas": {
                    "1": {
                        "id": "1",
                        "name": "剧",
                        "samples": {"2026-05-28": {"metrics": {"danmaku_uid_count": None}, "ranks": []}},
                    }
                },
            },
        }

        with (
            patch.object(fetch_rank_data, "upstash_request", return_value=0),
            patch.object(fetch_rank_data, "_load_repair_publish_sources", side_effect=lambda _platform: (
                json.dumps(payloads["latest"]), json.loads(json.dumps(payloads["latest"])),
                json.loads(json.dumps(payloads["trend"])),
            )),
            patch.object(fetch_rank_data, "load_archived_drama_ids", return_value=payloads.get("archived", {})),
            patch.object(fetch_rank_data, "publish_repaired_rank_snapshot") as publish_latest,
            patch.object(fetch_rank_data, "publish_normal_trend_v2") as publish_trend,
            patch.object(fetch_rank_data, "now_iso", return_value="2026-05-28T12:00:00+00:00"),
            patch("builtins.print"),
        ):
            fetch_rank_data.write_repaired_danmaku_layers(
                "missevan",
                "2026-05-28",
                {"1": 42},
                payloads,
            )

        latest_written = publish_latest.call_args.args[1]
        trend_written = publish_latest.call_args.args[2]
        self.assertEqual(latest_written["missevan"]["dramas"]["1"]["danmaku_uid_count"], 42)
        self.assertEqual(
            trend_written["dramas"]["1"]["samples"]["2026-05-28"]["metrics"][
                "danmaku_uid_count"
            ],
            42,
        )

    def test_is_empty_danmaku_value_preserves_zero(self) -> None:
        self.assertTrue(fetch_rank_data.is_empty_danmaku_value(None))
        self.assertTrue(fetch_rank_data.is_empty_danmaku_value(""))
        self.assertTrue(fetch_rank_data.is_empty_danmaku_value("   "))
        self.assertFalse(fetch_rank_data.is_empty_danmaku_value(0))
        self.assertFalse(fetch_rank_data.is_empty_danmaku_value("0"))
        self.assertFalse(fetch_rank_data.is_empty_danmaku_value(12))

    def test_collect_repair_ids_from_metrics_partial_latest_and_trend(self) -> None:
        responses = {
            "ranks:metrics:2026-05-28:missevan": {
                "version": 1,
                "date": "2026-05-28",
                "platform": "missevan",
                "generated_at": "2026-05-28T00:00:00+00:00",
                "dramas": {
                    "metrics-null": {"name": "metrics", "danmaku_uid_count": None},
                    "ok": {"name": "ok", "danmaku_uid_count": 0},
                },
            },
            "ranks:partial:missevan": {
                "version": 1,
                "platform": "missevan",
                "data": {"ranks": {}, "dramas": {"partial-empty": {"name": "partial", "danmaku_uid_count": ""}}},
            },
            "ranks:latest": {
                "version": 1,
                "missevan": {"ranks": {}, "dramas": {"latest-missing": {"name": "latest"}}},
                "manbo": {"ranks": {}, "dramas": {}},
            },
            "ranks:trend:missevan": {
                "version": 1,
                "platform": "missevan",
                "dates": ["2026-05-28"],
                "dramas": {
                    "trend-null": {
                        "id": "trend-null",
                        "name": "trend",
                        "samples": {"2026-05-28": {"metrics": {"danmaku_uid_count": None}, "ranks": []}},
                    }
                },
            },
        }

        with (
            patch.object(fetch_rank_data, "_load_upstash_json_strict", side_effect=lambda key: responses.get(key, {"records": {}})),
            patch.object(
                fetch_rank_data,
                "_load_normal_trend_v2_strict",
                return_value=responses["ranks:trend:missevan"],
            ),
        ):
            targets, sources, _payloads = fetch_rank_data.collect_null_danmaku_ids_from_layers("missevan", "2026-05-28", all_null_danmaku=True)

        self.assertEqual(targets, {"latest-missing", "trend-null"})
        self.assertEqual(sources["latest-missing"], ["latest"])
        self.assertEqual(sources["trend-null"], ["trend"])
        self.assertNotIn("ok", targets)

    def test_collect_repair_ids_includes_trend_null_when_latest_is_zero(self) -> None:
        responses = {
            "ranks:metrics:2026-05-28:missevan": {
                "version": 1,
                "date": "2026-05-28",
                "platform": "missevan",
                "generated_at": "2026-05-28T00:00:00+00:00",
                "dramas": {"93038": {"name": "剧目", "danmaku_uid_count": 0}},
            },
            "ranks:partial:missevan": {
                "version": 1,
                "platform": "missevan",
                "data": {"ranks": {}, "dramas": {"93038": {"name": "剧目", "danmaku_uid_count": 0}}},
            },
            "ranks:latest": {
                "version": 1,
                "missevan": {"ranks": {}, "dramas": {"93038": {"name": "剧目", "danmaku_uid_count": 0}}},
                "manbo": {"ranks": {}, "dramas": {}},
            },
            "ranks:trend:missevan": {
                "version": 1,
                "platform": "missevan",
                "dates": ["2026-05-28"],
                "dramas": {
                    "93038": {
                        "id": "93038",
                        "name": "剧目",
                        "samples": {"2026-05-28": {"metrics": {"danmaku_uid_count": None}, "ranks": []}},
                    }
                },
            },
        }

        with (
            patch.object(fetch_rank_data, "_load_upstash_json_strict", side_effect=lambda key: responses.get(key, {"records": {}})),
            patch.object(
                fetch_rank_data,
                "_load_normal_trend_v2_strict",
                return_value=responses["ranks:trend:missevan"],
            ),
        ):
            targets, sources, _payloads = fetch_rank_data.collect_null_danmaku_ids_from_layers("missevan", "2026-05-28", all_null_danmaku=True)

        self.assertEqual(targets, {"93038"})
        self.assertEqual(sources["93038"], ["trend"])

    def test_collect_repair_ids_skips_manbo_peak_only_entries(self) -> None:
        responses = {
            "ranks:metrics:2026-05-28:manbo": {
                "version": 1,
                "date": "2026-05-28",
                "platform": "manbo",
                "generated_at": "2026-05-28T00:00:00+00:00",
                "dramas": {
                    "peak-only": {"name": "只在巅峰榜", "danmaku_uid_count": None},
                    "hot-only": {"name": "热播榜", "danmaku_uid_count": None},
                    "peak-and-hot": {"name": "两个榜都有", "danmaku_uid_count": None},
                },
            },
            "ranks:partial:manbo": {
                "version": 1,
                "platform": "manbo",
                "data": {
                    "ranks": {
                        "peak": {"name": "巅峰榜", "items": [{"dramaId": "peak-only"}, {"dramaId": "peak-and-hot"}]},
                        "hot": {"name": "热播榜", "items": [{"dramaId": "hot-only"}, {"dramaId": "peak-and-hot"}]},
                    },
                    "dramas": {
                        "peak-only": {"name": "只在巅峰榜", "danmaku_uid_count": None},
                        "hot-only": {"name": "热播榜", "danmaku_uid_count": None},
                        "peak-and-hot": {"name": "两个榜都有", "danmaku_uid_count": None},
                    },
                },
            },
            "ranks:latest": {
                "version": 1,
                "missevan": {"ranks": {}, "dramas": {}},
                "manbo": {
                    "ranks": {
                        "peak": {"name": "巅峰榜", "items": [{"dramaId": "peak-only"}, {"dramaId": "peak-and-hot"}]},
                        "hot": {"name": "热播榜", "items": [{"dramaId": "hot-only"}, {"dramaId": "peak-and-hot"}]},
                    },
                    "dramas": {},
                },
            },
            "ranks:trend:manbo": {
                "version": 1,
                "platform": "manbo",
                "dates": ["2026-05-28"],
                "dramas": {
                    "peak-only": {
                        "id": "peak-only",
                        "name": "只在巅峰榜",
                        "samples": {
                            "2026-05-28": {
                                "metrics": {"danmaku_uid_count": None},
                                "ranks": [{"key": "peak", "name": "巅峰榜", "position": 1}],
                            }
                        },
                    },
                    "hot-only": {
                        "id": "hot-only",
                        "name": "热播榜",
                        "samples": {
                            "2026-05-28": {
                                "metrics": {"danmaku_uid_count": None},
                                "ranks": [{"key": "hot", "name": "热播榜", "position": 1}],
                            }
                        },
                    },
                    "peak-and-hot": {
                        "id": "peak-and-hot",
                        "name": "两个榜都有",
                        "samples": {
                            "2026-05-28": {
                                "metrics": {"danmaku_uid_count": None},
                                "ranks": [
                                    {"key": "peak", "name": "巅峰榜", "position": 2},
                                    {"key": "hot", "name": "热播榜", "position": 2},
                                ],
                            }
                        },
                    },
                },
            },
            "ongoing:manbo": {"records": {}},
        }

        with (
            patch.object(fetch_rank_data, "_load_upstash_json_strict", side_effect=lambda key: responses.get(key)),
            patch.object(
                fetch_rank_data,
                "_load_normal_trend_v2_strict",
                return_value=responses["ranks:trend:manbo"],
            ),
            patch.object(fetch_rank_data, "_load_upstash_json", side_effect=lambda key: responses.get(key)),
        ):
            targets, sources, _payloads = fetch_rank_data.collect_null_danmaku_ids_from_layers(
                "manbo", "2026-05-28", all_null_danmaku=True,
            )

        self.assertEqual(targets, {"hot-only", "peak-and-hot"})
        self.assertNotIn("peak-only", sources)

    def test_collect_repair_ids_keeps_manbo_peak_only_when_ongoing(self) -> None:
        responses = {
            "ranks:metrics:2026-05-28:manbo": {
                "version": 1,
                "date": "2026-05-28",
                "platform": "manbo",
                "dramas": {"peak-ongoing": {"name": "巅峰榜更新剧", "danmaku_uid_count": None}},
            },
            "ranks:partial:manbo": {
                "version": 1,
                "platform": "manbo",
                "data": {
                    "ranks": {"peak": {"name": "巅峰榜", "items": [{"dramaId": "peak-ongoing"}]}},
                    "dramas": {"peak-ongoing": {"name": "巅峰榜更新剧", "danmaku_uid_count": None}},
                },
            },
            "ranks:latest": {
                "version": 1,
                "missevan": {"ranks": {}, "dramas": {}},
                "manbo": {
                    "ranks": {"peak": {"name": "巅峰榜", "items": [{"dramaId": "peak-ongoing"}]}},
                    "dramas": {"peak-ongoing": {"name": "巅峰榜更新剧", "danmaku_uid_count": None}},
                },
            },
            "ranks:trend:manbo": {
                "version": 1,
                "platform": "manbo",
                "dates": ["2026-05-28"],
                "dramas": {
                    "peak-ongoing": {
                        "id": "peak-ongoing",
                        "name": "巅峰榜更新剧",
                        "samples": {
                            "2026-05-28": {
                                "metrics": {"danmaku_uid_count": None},
                                "ranks": [{"key": "peak", "name": "巅峰榜", "position": 1}],
                            }
                        },
                    }
                },
            },
            "ongoing:manbo": {
                "version": 1,
                "platform": "manbo",
                "records": {"peak-ongoing": {"dramaId": "peak-ongoing", "updateType": "weekly"}},
            },
        }

        with (
            patch.object(fetch_rank_data, "_load_upstash_json_strict", side_effect=lambda key: responses.get(key)),
            patch.object(
                fetch_rank_data,
                "_load_normal_trend_v2_strict",
                return_value=responses["ranks:trend:manbo"],
            ),
            patch.object(fetch_rank_data, "_load_upstash_json", side_effect=lambda key: responses.get(key)),
        ):
            targets, sources, _payloads = fetch_rank_data.collect_null_danmaku_ids_from_layers(
                "manbo", "2026-05-28", all_null_danmaku=True,
            )

        self.assertEqual(targets, {"peak-ongoing"})
        self.assertEqual(sources["peak-ongoing"], ["latest", "trend"])

    def test_collect_repair_ids_aborts_when_rewritten_layer_read_fails(self) -> None:
        def fake_request(command: list[object]) -> object:
            if command[:2] == ["GET", "ranks:latest"]:
                raise RuntimeError("temporary latest read failure")
            if command[0] == "GET":
                return json.dumps({"version": 1, "dramas": {}}, ensure_ascii=False)
            if command[0] == "SET":
                raise AssertionError("repair should not write after a read failure")
            raise AssertionError(command)

        with patch.object(fetch_rank_data, "upstash_request", side_effect=fake_request):
            with self.assertRaisesRegex(RuntimeError, "Failed to load ranks:latest"):
                fetch_rank_data.collect_null_danmaku_ids_from_layers("missevan", "2026-05-28")

    def test_repair_dry_run_does_not_fetch_or_write(self) -> None:
        payloads = {
            "metrics": {
                "version": 1,
                "date": "2026-05-28",
                "platform": "manbo",
                "dramas": {"600": {"name": "漫播剧", "danmaku_uid_count": None}},
            },
            "partial": {"version": 1, "platform": "manbo", "data": {"ranks": {}, "dramas": {}}},
            "latest": {"version": 1, "missevan": {"ranks": {}, "dramas": {}}, "manbo": {"ranks": {}, "dramas": {}}},
            "trend": {"version": 1, "platform": "manbo", "dates": [], "dramas": {}},
        }

        with (
            patch.object(fetch_rank_data, "collect_null_danmaku_ids_from_layers", return_value=({"600"}, {"600": ["metrics"]}, payloads)),
            patch.object(fetch_rank_data, "fetch_one_manbo_danmaku_count", side_effect=AssertionError("should not fetch")),
            patch.object(fetch_rank_data, "upstash_request", side_effect=AssertionError("should not write")),
            patch("builtins.print"),
        ):
            result = fetch_rank_data.repair_null_danmaku_for_platform("manbo", "2026-05-28", dry_run=True)

        self.assertEqual(result["targets"], ["600"])
        self.assertEqual(result["repaired"], {})

    def test_repair_writes_same_count_to_all_layers(self) -> None:
        payloads = {
            "metrics": {
                "version": 1,
                "date": "2026-05-28",
                "platform": "manbo",
                "generated_at": "old",
                "dramas": {"600": {"name": "漫播剧", "danmaku_uid_count": None}},
            },
            "partial": {
                "version": 1,
                "platform": "manbo",
                "data": {"ranks": {}, "dramas": {"600": {"name": "漫播剧", "danmaku_uid_count": None}}},
            },
            "latest": {
                "version": 1,
                "missevan": {"ranks": {}, "dramas": {}},
                "manbo": {"ranks": {}, "dramas": {"600": {"name": "漫播剧", "danmaku_uid_count": None}}},
            },
            "trend": {
                "version": 1,
                "platform": "manbo",
                "dates": ["2026-05-28"],
                "dramas": {
                    "600": {
                        "id": "600",
                        "name": "漫播剧",
                        "samples": {"2026-05-28": {"metrics": {"danmaku_uid_count": None}, "ranks": []}},
                    }
                },
            },
        }
        with (
            patch.object(fetch_rank_data, "collect_null_danmaku_ids_from_layers", return_value=({"600"}, {"600": ["metrics", "partial", "latest", "trend"]}, payloads)),
            patch.object(fetch_rank_data, "fetch_one_manbo_danmaku_count", return_value=("600", 42)),
            patch.object(fetch_rank_data, "upstash_request", return_value=0),
            patch.object(fetch_rank_data, "_load_repair_publish_sources", side_effect=lambda _platform: (
                json.dumps(payloads["latest"]), json.loads(json.dumps(payloads["latest"])),
                json.loads(json.dumps(payloads["trend"])),
            )),
            patch.object(fetch_rank_data, "load_archived_drama_ids", return_value=payloads.get("archived", {})),
            patch.object(fetch_rank_data, "publish_repaired_rank_snapshot") as publish_latest,
            patch.object(fetch_rank_data, "publish_normal_trend_v2") as publish_trend,
            patch.object(fetch_rank_data, "now_iso", return_value="2026-05-28T12:00:00+00:00"),
            patch("builtins.print"),
        ):
            result = fetch_rank_data.repair_null_danmaku_for_platform("manbo", "2026-05-28")

        self.assertEqual(result["repaired"], {"600": 42})
        latest_written = publish_latest.call_args.args[1]
        trend_written = publish_latest.call_args.args[2]
        self.assertEqual(latest_written["manbo"]["dramas"]["600"]["danmaku_uid_count"], 42)
        trend_metrics = trend_written["dramas"]["600"]["samples"]["2026-05-28"]["metrics"]
        self.assertEqual(trend_metrics["danmaku_uid_count"], 42)

    def test_repair_does_not_copy_cached_metrics_into_target_date(self) -> None:
        history_date = "2026-10-01"
        cached_at = "2026-07-01T12:00:00+00:00"
        generated_at = "2026-10-01T12:00:00+00:00"
        cached_metrics = {
            "view_count": 855745,
            "favorite_count": 200,
            "subscription_num": 300,
            "reward_num": 400,
            "reward_total": 500,
            "pay_count": 600,
            "diamond_value": 700,
        }
        cases = {
            "missing-drama": None,
            "missing-sample": None,
            "missing-metrics": {"ranks": []},
            "invalid-metrics": {"metrics": None, "ranks": []},
            "missing-fields": {"metrics": {"danmaku_uid_count": None}, "ranks": []},
            "existing-values": {
                "metrics": {
                    "view_count": None,
                    "favorite_count": 0,
                    "pay_count": 123,
                    "danmaku_uid_count": None,
                },
                "ranks": [{"key": "hot", "rank": 1}],
            },
        }
        for platform in fetch_rank_data.PLATFORMS:
            for case, target_sample in cases.items():
                for count in (0, 42):
                    with self.subTest(platform=platform, case=case, count=count):
                        samples = {
                            "2026-07-01": {"metrics": dict(cached_metrics), "ranks": []},
                        }
                        if target_sample is not None:
                            samples[history_date] = json.loads(json.dumps(target_sample))
                        payloads = {
                            "latest": {
                                "_meta": {"updated_at": cached_at},
                                platform: {
                                    "ranks": {},
                                    "dramas": {"600": {
                                        "name": "drama",
                                        **cached_metrics,
                                        "danmaku_uid_count": None,
                                        "fetched_at": cached_at,
                                    }},
                                },
                            },
                            "trend": {
                                "platform": platform,
                                "dates": sorted(samples),
                                "dramas": {} if case == "missing-drama" else {
                                    "600": {"id": "600", "name": "drama", "samples": samples},
                                },
                            },
                            "archived": {},
                        }
                        with (
                            patch.object(fetch_rank_data, "collect_null_danmaku_ids_from_layers",
                                         return_value=({"600"}, {"600": ["latest"]}, payloads)),
                            patch.object(fetch_rank_data, "_repair_one_danmaku", return_value=("600", count)),
                            patch.object(fetch_rank_data, "_load_repair_publish_sources", side_effect=lambda _platform: (
                                json.dumps(payloads["latest"]), json.loads(json.dumps(payloads["latest"])),
                                json.loads(json.dumps(payloads["trend"])),
                            )),
                            patch.object(fetch_rank_data, "load_archived_drama_ids", return_value=payloads.get("archived", {})),
                            patch.object(fetch_rank_data, "publish_repaired_rank_snapshot") as publish_latest,
                            patch.object(fetch_rank_data, "publish_normal_trend_v2") as publish_trend,
                            patch.object(fetch_rank_data, "now_iso", return_value=generated_at),
                            patch.object(fetch_rank_data, "upstash_request", side_effect=AssertionError("offline test")),
                            patch("builtins.print"),
                        ):
                            result = fetch_rank_data.repair_null_danmaku_for_platform(platform, history_date)

                        self.assertEqual(result["repaired"], {"600": count})
                        written_samples = publish_latest.call_args.args[2]["dramas"]["600"]["samples"]
                        written_sample = written_samples[history_date]
                        expected_metrics = dict((target_sample or {}).get("metrics") or {})
                        expected_metrics["danmaku_uid_count"] = count
                        self.assertEqual(written_sample["metrics"], expected_metrics)
                        self.assertEqual(written_sample["ranks"], (target_sample or {}).get("ranks", []))
                        self.assertEqual(written_sample["generated_at"], generated_at)
                        if case != "missing-drama":
                            self.assertEqual(written_samples["2026-07-01"]["metrics"], cached_metrics)
                        latest_entry = publish_latest.call_args.args[1][platform]["dramas"]["600"]
                        self.assertEqual(latest_entry["danmaku_uid_count"], count)
                        self.assertEqual({field: latest_entry[field] for field in cached_metrics}, cached_metrics)

    def test_repair_creates_metric_entry_when_target_only_in_trend(self) -> None:
        payloads = {
            "metrics": {"version": 1, "date": "2026-05-28", "platform": "missevan", "dramas": {}},
            "partial": {"version": 1, "platform": "missevan", "data": {"ranks": {}, "dramas": {}}},
            "latest": {"version": 1, "missevan": {"ranks": {}, "dramas": {}}, "manbo": {"ranks": {}, "dramas": {}}},
            "trend": {
                "version": 1,
                "platform": "missevan",
                "dates": ["2026-05-28"],
                "dramas": {
                    "93038": {
                        "id": "93038",
                        "name": "猫耳剧",
                        "cover": "cover-a",
                        "maincvs": ["甲"],
                        "samples": {
                            "2026-05-28": {
                                "metrics": {"view_count": 123, "danmaku_uid_count": None},
                                "ranks": [],
                            }
                        },
                    }
                },
            },
        }
        with (
            patch.object(fetch_rank_data, "collect_null_danmaku_ids_from_layers", return_value=({"93038"}, {"93038": ["trend"]}, payloads)),
            patch.object(fetch_rank_data, "fetch_one_missevan_danmaku_count", return_value=("93038", 7)),
            patch.object(fetch_rank_data, "upstash_request", return_value=0),
            patch.object(fetch_rank_data, "_load_repair_publish_sources", side_effect=lambda _platform: (
                json.dumps(payloads["latest"]), json.loads(json.dumps(payloads["latest"])),
                json.loads(json.dumps(payloads["trend"])),
            )),
            patch.object(fetch_rank_data, "load_archived_drama_ids", return_value=payloads.get("archived", {})),
            patch.object(fetch_rank_data, "publish_repaired_rank_snapshot") as publish_latest,
            patch.object(fetch_rank_data, "publish_normal_trend_v2"),
            patch.object(fetch_rank_data, "now_iso", return_value="2026-05-28T12:00:00+00:00"),
            patch("builtins.print"),
        ):
            fetch_rank_data.repair_null_danmaku_for_platform("missevan", "2026-05-28")

        latest_entry = publish_latest.call_args.args[1]["missevan"]["dramas"]["93038"]
        self.assertEqual(latest_entry["name"], "猫耳剧")
        self.assertEqual(latest_entry["cover"], "cover-a")
        self.assertEqual(latest_entry["maincvs"], ["甲"])
        self.assertEqual(latest_entry["view_count"], 123)
        self.assertEqual(latest_entry["danmaku_uid_count"], 7)

    def test_repair_writes_completed_counts_when_retry_hits_418(self) -> None:
        payloads = {
            "metrics": {
                "version": 1,
                "date": "2026-05-28",
                "platform": "missevan",
                "dramas": {
                    "ok": {"name": "已成功", "danmaku_uid_count": None},
                    "rate-limited": {"name": "限频", "danmaku_uid_count": None},
                },
            },
            "partial": {"version": 1, "platform": "missevan", "data": {"ranks": {}, "dramas": {}}},
            "latest": {"version": 1, "missevan": {"ranks": {}, "dramas": {}}, "manbo": {"ranks": {}, "dramas": {}}},
            "trend": {"version": 1, "platform": "missevan", "dates": [], "dramas": {}},
        }

        with (
            patch.object(
                fetch_rank_data,
                "collect_null_danmaku_ids_from_layers",
                return_value=({"ok", "rate-limited"}, {"ok": ["metrics"], "rate-limited": ["metrics"]}, payloads),
            ),
            patch.object(
                fetch_rank_data,
                "_repair_one_danmaku",
                side_effect=[("ok", 1), RuntimeError("temporary"), RuntimeError("HTTP_418")],
            ),
            patch.object(fetch_rank_data, "write_repaired_danmaku_layers") as write_layers,
            patch("builtins.print"),
        ):
            with self.assertRaisesRegex(RuntimeError, "HTTP_418"):
                fetch_rank_data.repair_null_danmaku_for_platform("missevan", "2026-05-28")

        write_layers.assert_called_once_with("missevan", "2026-05-28", {"ok": 1}, payloads)

    def test_repair_stops_when_missevan_getdm_returns_418(self) -> None:
        payloads = {
            "metrics": {
                "version": 1,
                "date": "2026-05-28",
                "platform": "missevan",
                "dramas": {
                    "ok": {"name": "已成功", "danmaku_uid_count": None},
                    "rate-limited": {"name": "限频", "danmaku_uid_count": None},
                },
            },
            "partial": {"version": 1, "platform": "missevan", "data": {"ranks": {}, "dramas": {}}},
            "latest": {"version": 1, "missevan": {"ranks": {}, "dramas": {}}, "manbo": {"ranks": {}, "dramas": {}}},
            "trend": {"version": 1, "platform": "missevan", "dates": [], "dramas": {}},
        }

        class FakeRequester:
            def request_json(self, url: str) -> dict:
                if "ok" in url:
                    return {"info": {"episodes": {"episode": []}}}
                return {"info": {"episodes": {"episode": [{"need_pay": 1, "sound_id": "41801"}]}}}

        response = requests.Response()
        response.status_code = 418
        response.url = "https://www.missevan.com/sound/getdm?soundid=41801"

        with (
            patch.object(
                fetch_rank_data,
                "collect_null_danmaku_ids_from_layers",
                return_value=({"ok", "rate-limited"}, {"ok": ["metrics"], "rate-limited": ["metrics"]}, payloads),
            ),
            patch.object(fetch_rank_data, "MissevanRequester", return_value=FakeRequester()),
            patch.object(fetch_rank_data.requests, "get", return_value=response),
            patch.object(fetch_rank_data, "write_repaired_danmaku_layers") as write_layers,
            patch.object(fetch_rank_data.time, "sleep"),
            patch("builtins.print"),
        ):
            with self.assertRaisesRegex(RuntimeError, "HTTP_418"):
                fetch_rank_data.repair_null_danmaku_for_platform("missevan", "2026-05-28")

        write_layers.assert_called_once_with("missevan", "2026-05-28", {"ok": 0}, payloads)

    def test_missevan_repair_retries_unknown_payment_without_publishing_a_zero(self) -> None:
        requester = Mock()
        requester.request_json.side_effect = lambda url: {"info": {"episodes": {"episode": (
            [{"sound_id": "1", "price": 0.0}] if url.endswith("=361") else []
        )}}}
        payloads = {}
        with (
            patch.object(fetch_rank_data, "collect_null_danmaku_ids_from_layers",
                         return_value=({"361", "362"}, {}, payloads)),
            patch.object(fetch_rank_data, "MissevanRequester", return_value=requester),
            patch.object(fetch_rank_data, "_load_upstash_json") as load_library,
            patch.object(fetch_rank_data.requests, "get") as get,
            patch.object(fetch_rank_data, "write_repaired_danmaku_layers") as publish,
            patch("builtins.print"),
        ):
            result = fetch_rank_data.repair_null_danmaku_for_platform("missevan", "2026-05-28", attempts=2)

        id_requests = [request.args[0].rsplit("=", 1)[1] for request in requester.request_json.call_args_list]
        self.assertEqual(id_requests, ["361", "362", "361", "361"])
        self.assertEqual(result["failed"], ["361"])
        self.assertEqual(result["repaired"], {"362": 0})
        publish.assert_called_once_with("missevan", "2026-05-28", {"362": 0}, payloads)
        load_library.assert_not_called()
        get.assert_not_called()

    def test_missevan_repair_shares_one_upstash_read_across_403_targets_and_retries(self) -> None:
        forbidden = requests.Response()
        forbidden.status_code = 403
        requester = Mock()
        requester.request_json.side_effect = requests.HTTPError(response=forbidden)
        payloads = {}
        dm_response = Mock(text='<i><d p="0,0,0,0,0,0,u1"/></i>')
        with (
            patch.object(fetch_rank_data, "collect_null_danmaku_ids_from_layers",
                         return_value=({"361", "362"}, {}, payloads)),
            patch.object(fetch_rank_data, "MissevanRequester", return_value=requester),
            patch.object(fetch_rank_data, "_load_upstash_json", return_value={
                "361": {"paidSoundIds": ["101"]},
                "362": {"paidSoundIds": ["102"]},
            }) as load_library,
            patch.object(fetch_rank_data.requests, "get", side_effect=[
                requests.Timeout("first episode timed out"), dm_response, dm_response,
            ]) as get,
            patch.object(fetch_rank_data.time, "sleep"),
            patch.object(fetch_rank_data, "write_repaired_danmaku_layers") as publish,
            patch("builtins.print"),
        ):
            result = fetch_rank_data.repair_null_danmaku_for_platform("missevan", "2026-05-28", attempts=1)

        load_library.assert_called_once_with("missevan:info:v2")
        self.assertEqual([req.args[0].rsplit("=", 1)[1] for req in requester.request_json.call_args_list],
                         ["361", "362", "361"])
        self.assertEqual([req.args[0].rsplit("=", 1)[1] for req in get.call_args_list], ["101", "102", "101"])
        self.assertEqual(result["failed"], [])
        self.assertEqual(result["repaired"], {"361": 1, "362": 1})
        publish.assert_called_once_with("missevan", "2026-05-28", {"361": 1, "362": 1}, payloads)


class RankRejectionFilteringTests(unittest.TestCase):
    def test_rejected_id_is_filtered_from_multi_drama_item_without_dropping_series(self) -> None:
        store = {
            "missevan": {
                "ranks": {
                    "peak": {
                        "items": [
                            {"name": "系列剧", "dramaIds": ["100", "200"]},
                            {"dramaId": "300"},
                        ]
                    }
                }
            }
        }

        fetch_rank_data.remove_drama_ids_from_rank_items(store, "missevan", {"100", "300"})

        self.assertEqual(
            store["missevan"]["ranks"]["peak"]["items"],
            [{"name": "系列剧", "dramaIds": ["200"]}],
        )


class ManboCvLookupTests(unittest.TestCase):
    def test_lookup_cvs_displays_unknown_marker_as_unavailable(self) -> None:
        store = {
            "missevan": {"dramas": {}},
            "manbo": {"dramas": {"201": {"name": "测试剧"}}},
        }

        def load_remote(key: str):
            if key == "missevan:info:v2":
                return {}
            if key == "manbo:info:v2":
                return {
                    "records": [
                        {
                            "dramaId": "201",
                            "mainCvIds": [],
                            "mainCvNames": ["主役未知"],
                        }
                    ]
                }
            raise AssertionError(key)

        with patch.object(fetch_rank_data, "_load_upstash_json", side_effect=load_remote), patch("builtins.print"):
            fetch_rank_data.lookup_cvs(store)

        self.assertEqual(store["manbo"]["dramas"]["201"]["maincvs"], ["暂无"])

    def test_lookup_cvs_falls_back_to_nicknames_when_main_cv_names_are_blank(self) -> None:
        store = {
            "missevan": {"dramas": {}},
            "manbo": {
                "dramas": {
                    "201": {"name": "测试剧"},
                }
            },
        }

        def load_remote(key: str):
            if key == "missevan:info:v2":
                return {}
            if key == "manbo:info:v2":
                return {
                    "records": [
                        {
                            "dramaId": "201",
                            "mainCvNames": ["规范名甲", ""],
                            "mainCvNicknames": ["接口昵称甲", "接口昵称乙"],
                            "catalog": 1,
                            "needpay": True,
                            "createTime": "2026.05",
                        }
                    ]
                }
            raise AssertionError(key)

        with patch.object(fetch_rank_data, "_load_upstash_json", side_effect=load_remote), patch("builtins.print"):
            fetch_rank_data.lookup_cvs(store)

        self.assertEqual(store["manbo"]["dramas"]["201"]["maincvs"], ["规范名甲", "接口昵称乙"])


class MissevanCvLookupTests(unittest.TestCase):
    def test_lookup_cvs_displays_unknown_marker_as_unavailable(self) -> None:
        store = {
            "missevan": {"dramas": {"94602": {"name": "测试剧"}}},
            "manbo": {"dramas": {}},
        }

        def load_remote(key: str):
            if key == "missevan:info:v2":
                return {"94602": {"fallbackCvNames": ["主役未知"]}}
            if key == "manbo:info:v2":
                return {"records": []}
            raise AssertionError(key)

        with patch.object(fetch_rank_data, "_load_upstash_json", side_effect=load_remote), patch("builtins.print"):
            fetch_rank_data.lookup_cvs(store)

        self.assertEqual(store["missevan"]["dramas"]["94602"]["maincvs"], ["暂无"])

    def test_lookup_cvs_includes_name_only_main_cv(self) -> None:
        store = {
            "missevan": {"dramas": {"94602": {"name": "测试剧"}}},
            "manbo": {"dramas": {}},
        }

        def load_remote(key: str):
            if key == "missevan:info:v2":
                return {
                    "94602": {
                        "maincvs": [3946],
                        "cvnames": {"3946": "辰朔"},
                        "fallbackCvNames": ["林风"],
                    }
                }
            if key == "manbo:info:v2":
                return {"records": []}
            raise AssertionError(key)

        with patch.object(fetch_rank_data, "_load_upstash_json", side_effect=load_remote), patch("builtins.print"):
            fetch_rank_data.lookup_cvs(store)

        self.assertEqual(store["missevan"]["dramas"]["94602"]["maincvs"], ["辰朔", "林风"])

    def test_lookup_cvs_queues_existing_records_with_missing_cover(self) -> None:
        store = {
            "missevan": {"dramas": {"100": {"name": "猫耳剧"}}},
            "manbo": {"dramas": {"200": {"name": "漫播剧"}}},
        }

        def load_remote(key: str):
            if key == "missevan:info:v2":
                return {"100": {"cover": "", "maincvs": [1, 2], "cvnames": {"1": "甲", "2": "乙"}}}
            if key == "manbo:info:v2":
                return {"records": [{"dramaId": "200", "cover": "", "mainCvNames": ["丙", "丁"]}]}
            raise AssertionError(key)

        with (
            patch.object(fetch_rank_data, "_load_upstash_json", side_effect=load_remote),
            patch.object(fetch_rank_data, "append_new_drama_ids_atomic") as append_queue,
            patch("builtins.print"),
        ):
            fetch_rank_data.lookup_cvs(store)

        append_queue.assert_called_once_with(["100"], ["200"])

    def test_lookup_cvs_does_not_queue_non_numeric_drama_ids(self) -> None:
        store = {
            "missevan": {"dramas": {}},
            "manbo": {"dramas": {"drama-1": {"name": "测试占位"}, "200": {"name": "有效剧"}}},
        }
        with (
            patch.object(fetch_rank_data, "_load_upstash_json", side_effect=[{}, {"records": []}]),
            patch.object(fetch_rank_data, "append_new_drama_ids_atomic") as append_queue,
            patch("builtins.print"),
        ):
            fetch_rank_data.lookup_cvs(store)

        append_queue.assert_called_once_with([], ["200"])

    def test_filter_archived_dramas_removes_cache_and_rank_items(self) -> None:
        store = {
            "missevan": {"dramas": {}, "ranks": {}},
            "manbo": {
                "dramas": {
                    "200": {"name": "已归档"},
                    "201": {"name": "有效剧"},
                },
                "ranks": {
                    "hot": {
                        "items": [
                            {"dramaId": "200"},
                            {"dramaId": "201"},
                        ]
                    }
                },
            },
        }

        def load_archive(key: str):
            if key == "missevan:info:archive:v1":
                return {"version": 1, "platform": "missevan", "records": {}}
            if key == "manbo:info:archive:v1":
                return {
                    "version": 1,
                    "platform": "manbo",
                    "records": {"200": {"record": {"dramaId": "200"}}},
                }
            raise AssertionError(key)

        with (
            patch.object(fetch_rank_data, "_load_upstash_json_strict", side_effect=load_archive),
            patch("builtins.print"),
        ):
            fetch_rank_data.filter_archived_dramas(store)

        self.assertEqual(set(store["manbo"]["dramas"]), {"201"})
        self.assertEqual(store["manbo"]["ranks"]["hot"]["items"], [{"dramaId": "201"}])

    def test_archived_drama_ids_rejects_version_and_platform_mismatch(self) -> None:
        invalid_payloads = (
            ({"version": 2, "platform": "manbo", "records": {}}, "unsupported version"),
            ({"version": 1, "platform": "missevan", "records": {}}, "platform mismatch"),
        )

        for payload, error in invalid_payloads:
            with self.subTest(error=error):
                with self.assertRaisesRegex(RuntimeError, error):
                    fetch_rank_data.archived_drama_ids(
                        payload,
                        platform="manbo",
                        key="manbo:info:archive:v1",
                    )

    def test_filter_archived_dramas_fails_closed_without_mutating_store(self) -> None:
        store = {
            "missevan": {"dramas": {"100": {"name": "猫耳剧"}}, "ranks": {}},
            "manbo": {"dramas": {"200": {"name": "漫播剧"}}, "ranks": {}},
        }
        original = json.loads(json.dumps(store, ensure_ascii=False))

        def load_archive(key: str):
            if key == "missevan:info:archive:v1":
                return {
                    "version": 1,
                    "platform": "missevan",
                    "records": {"100": {"record": {"dramaId": "100"}}},
                }
            if key == "manbo:info:archive:v1":
                return {"version": 1, "platform": "missevan", "records": {}}
            raise AssertionError(key)

        with (
            patch.object(
                fetch_rank_data,
                "_load_upstash_json_strict",
                side_effect=load_archive,
            ),
            patch("builtins.print"),
        ):
            with self.assertRaisesRegex(RuntimeError, "platform mismatch"):
                fetch_rank_data.filter_archived_dramas(store)

        self.assertEqual(store, original)


class RepairPublicationConcurrencyTests(unittest.TestCase):
    day = "2026-10-19"

    def seed(self, platform="manbo", fake=None):
        fake = fake or FakeUpstash()
        other = "missevan" if platform == "manbo" else "manbo"
        latest = {
            "_meta": {"updated_at": "before", "capture_started_at": "keep"},
            platform: {"ranks": {"hot": {"items": ["600", "601"]}}, "dramas": {
                "600": {"name": "target", "view_count": 10, "danmaku_uid_count": None},
                "601": {"name": "untouched", "danmaku_uid_count": 11},
            }},
            other: {"ranks": {"peak": {"items": [{"name": "unmapped", "dramaIds": []}]}},
                    "dramas": {"other": {"danmaku_uid_count": None}}},
        }
        trend = {"platform": platform, "dates": [self.day], "dramas": {
            "600": {"version": 2, "id": "600", "name": "target", "samples": {
                self.day: {"metrics": {"view_count": 10, "danmaku_uid_count": None},
                           "ranks": [{"key": "hot", "position": 1}]},
            }},
            "601": {"version": 2, "id": "601", "name": "untouched", "lastRank": {"date": "keep"},
                    "samples": {self.day: {"metrics": {"danmaku_uid_count": 11}, "ranks": []}}},
        }}
        payloads = {"latest": copy.deepcopy(latest), "trend": copy.deepcopy(trend)}
        fake.strings["ranks:latest"] = json.dumps(latest)
        key = upstash_v2.NORMAL_TREND_V2_KEYS[platform]
        fake.hashes[key] = {"__meta__": json.dumps({"revision": "before", "dates": [self.day]})}
        fake.hashes[key].update({k: json.dumps(e) for k, e in trend["dramas"].items()})
        other_key = upstash_v2.NORMAL_TREND_V2_KEYS[other]
        fake.hashes[other_key] = {"__meta__": '{"revision":"other"}', "other": "{}"}
        return fake, payloads, other

    def publish(self, fake, payloads, platform="manbo", archived=None):
        with (
            patch.object(fetch_rank_data, "upstash_request", side_effect=fake),
            patch.object(fetch_rank_data, "load_archived_drama_ids", return_value=archived or {}),
            patch.object(fetch_rank_data, "now_iso", return_value="2026-10-19T02:00:00+00:00"),
            patch("builtins.print"),
        ):
            fetch_rank_data.write_repaired_danmaku_layers(platform, self.day, {"600": 0}, payloads)

    def test_fresh_other_platform_and_unrelated_target_metrics_survive_repair(self):
        for platform in fetch_rank_data.PLATFORMS:
            with self.subTest(platform=platform):
                fake, payloads, other = self.seed(platform)
                remote = json.loads(fake.strings["ranks:latest"])
                remote[other]["new_publication"] = {"peak_count": 50}
                remote[platform]["dramas"]["600"]["view_count"] = 999
                remote[platform]["dramas"]["600"]["PaidEpisodesCount"] = 5
                remote[platform]["dramas"]["601"]["danmaku_uid_count"] = 88
                fake.strings["ranks:latest"] = json.dumps(remote)
                hashes_before = copy.deepcopy(fake.hashes)
                key = upstash_v2.NORMAL_TREND_V2_KEYS[platform]
                target = json.loads(fake.hashes[key]["600"])
                target["samples"][self.day]["metrics"]["view_count"] = 999
                target["samples"][self.day]["metrics"]["PaidEpisodesCount"] = 5
                fake.hashes[key]["600"] = json.dumps(target)
                self.publish(fake, payloads, platform, archived={other: {"other"}})
                result = json.loads(fake.strings["ranks:latest"])
                self.assertEqual(result[other], remote[other])
                self.assertEqual(result[platform]["ranks"], remote[platform]["ranks"])
                self.assertEqual(result[platform]["dramas"]["601"], remote[platform]["dramas"]["601"])
                entry = result[platform]["dramas"]["600"]
                self.assertEqual((entry["danmaku_uid_count"], entry["view_count"]), (0, 999))
                self.assertEqual(entry["PaidEpisodesCount"], 5)
                self.assertEqual(result["_meta"]["capture_started_at"], "keep")
                self.assertEqual(fake.hashes[upstash_v2.NORMAL_TREND_V2_KEYS[other]], hashes_before[upstash_v2.NORMAL_TREND_V2_KEYS[other]])
                self.assertEqual(json.loads(fake.hashes[key]["601"]), json.loads(hashes_before[key]["601"]))
                metrics = json.loads(fake.hashes[key]["600"])["samples"][self.day]["metrics"]
                self.assertEqual(metrics, {"view_count": 999, "danmaku_uid_count": 0, "PaidEpisodesCount": 5})
                resources = json.loads(fake.strings["ranks:meta"])["normal"]["resources"]
                self.assertIn("ranks:latest", resources)
                self.assertIn(key, resources)

    def test_repair_clears_the_unavailable_flag_only_on_the_repaired_trend_sample(self):
        fake, payloads, _ = self.seed("missevan")
        key = upstash_v2.NORMAL_TREND_V2_KEYS["missevan"]
        for drama_id in ("600", "601"):
            target = json.loads(fake.hashes[key][drama_id])
            target["samples"][self.day]["danmaku_uid_unavailable"] = True
            target["samples"][self.day]["metrics"]["danmaku_uid_count"] = None
            fake.hashes[key][drama_id] = json.dumps(target)

        self.publish(fake, payloads, "missevan")

        repaired = json.loads(fake.hashes[key]["600"])["samples"][self.day]
        untouched = json.loads(fake.hashes[key]["601"])["samples"][self.day]
        self.assertEqual(repaired["metrics"]["danmaku_uid_count"], 0)
        self.assertNotIn("danmaku_uid_unavailable", repaired)
        self.assertIsNone(untouched["metrics"]["danmaku_uid_count"])
        self.assertTrue(untouched["danmaku_uid_unavailable"])

    def test_already_repaired_values_including_zero_are_not_overwritten(self):
        for value in (0, 99):
            with self.subTest(value=value):
                fake, payloads, _ = self.seed()
                latest = json.loads(fake.strings["ranks:latest"])
                latest["manbo"]["dramas"]["600"]["danmaku_uid_count"] = value
                fake.strings["ranks:latest"] = json.dumps(latest)
                key = upstash_v2.NORMAL_TREND_V2_KEYS["manbo"]
                entry = json.loads(fake.hashes[key]["600"])
                entry["samples"][self.day]["metrics"]["danmaku_uid_count"] = value
                fake.hashes[key]["600"] = json.dumps(entry)
                before_strings, before_hashes = copy.deepcopy(fake.strings), copy.deepcopy(fake.hashes)
                self.publish(fake, payloads)
                self.assertEqual(fake.strings, before_strings)
                self.assertEqual(fake.hashes, before_hashes)
                self.assertFalse(any(c[0] == "EVAL" for c in fake.commands))

    def test_archived_or_concurrently_deleted_drama_is_not_recreated(self):
        for deleted in (False, True):
            with self.subTest(deleted=deleted):
                fake, payloads, _ = self.seed()
                if deleted:
                    latest = json.loads(fake.strings["ranks:latest"])
                    del latest["manbo"]["dramas"]["600"]
                    fake.strings["ranks:latest"] = json.dumps(latest)
                before = (copy.deepcopy(fake.strings), copy.deepcopy(fake.hashes))
                self.publish(fake, payloads, archived={} if deleted else {"manbo": {"600"}})
                self.assertEqual((fake.strings, fake.hashes), before)

    def test_repair_refreshes_unchanged_cached_latest_when_only_trend_was_empty(self):
        fake, payloads, _ = self.seed()
        latest = json.loads(fake.strings["ranks:latest"])
        latest["manbo"]["dramas"]["600"].update(danmaku_uid_count=10, fetched_at="old")
        payloads["latest"] = copy.deepcopy(latest)
        fake.strings["ranks:latest"] = json.dumps(latest)
        self.publish(fake, payloads)
        self.assertEqual(json.loads(fake.strings["ranks:latest"])["manbo"]["dramas"]["600"]["danmaku_uid_count"], 0)

    def test_repair_preserves_same_count_with_newer_capture_time(self):
        fake, payloads, _ = self.seed()
        payloads["latest"]["manbo"]["dramas"]["600"].update(danmaku_uid_count=10, fetched_at="old")
        latest = copy.deepcopy(payloads["latest"])
        latest["manbo"]["dramas"]["600"]["fetched_at"] = "newer"
        fake.strings["ranks:latest"] = json.dumps(latest)
        key = upstash_v2.NORMAL_TREND_V2_KEYS["manbo"]
        entry = json.loads(fake.hashes[key]["600"])
        entry["samples"][self.day].update(generated_at="newer")
        entry["samples"][self.day]["metrics"]["danmaku_uid_count"] = 10
        payloads["trend"]["dramas"]["600"]["samples"][self.day].update(generated_at="old")
        payloads["trend"]["dramas"]["600"]["samples"][self.day]["metrics"]["danmaku_uid_count"] = 10
        fake.hashes[key]["600"] = json.dumps(entry)
        before = (copy.deepcopy(fake.strings), copy.deepcopy(fake.hashes))
        self.publish(fake, payloads)
        self.assertEqual((fake.strings, fake.hashes), before)

    def test_latest_or_trend_race_rejects_both_writes(self):
        for resource in ("latest", "trend"):
            with self.subTest(resource=resource):
                class RacingUpstash(FakeUpstash):
                    raced = False

                    def __call__(self, command):
                        if command[:2] == ["EVAL", upstash_v2.REPAIR_RANK_ACTIVATE_SCRIPT] and not self.raced:
                            self.raced = True
                            if resource == "latest":
                                latest = json.loads(self.strings["ranks:latest"])
                                latest["missevan"]["newer"] = True
                                self.strings["ranks:latest"] = json.dumps(latest)
                            else:
                                self.hashes[upstash_v2.NORMAL_TREND_V2_KEYS["manbo"]]["__meta__"] = '{"revision":"newer"}'
                        return super().__call__(command)

                fake, payloads, _ = self.seed(fake=RacingUpstash())
                old_latest = fake.strings["ranks:latest"]
                key = upstash_v2.NORMAL_TREND_V2_KEYS["manbo"]
                before_trend = copy.deepcopy(fake.hashes[key])
                with self.assertRaisesRegex(RuntimeError, "Concurrent update"):
                    self.publish(fake, payloads)
                latest = json.loads(fake.strings["ranks:latest"])
                self.assertIsNone(latest["manbo"]["dramas"]["600"]["danmaku_uid_count"])
                self.assertNotIn("ranks:meta", fake.strings)
                self.assertEqual(fake.hashes[key]["600"], before_trend["600"])
                if resource == "latest":
                    self.assertTrue(latest["missevan"]["newer"])
                    self.assertEqual(fake.hashes[key], before_trend)
                else:
                    self.assertEqual(fake.strings["ranks:latest"], old_latest)
                    self.assertEqual(fake.hashes[key]["__meta__"], '{"revision":"newer"}')

    def test_metadata_race_retries_without_losing_other_resources(self):
        class RacingMetaUpstash(FakeUpstash):
            raced = False

            def __call__(self, command):
                if command[:2] == ["EVAL", upstash_v2.REPAIR_RANK_ACTIVATE_SCRIPT] and not self.raced:
                    self.raced = True
                    self.strings["ranks:meta"] = json.dumps({"cv": {"resources": {"newer": {"value": 1}}}})
                return super().__call__(command)

        fake, payloads, _ = self.seed(fake=RacingMetaUpstash())
        self.publish(fake, payloads)
        meta = json.loads(fake.strings["ranks:meta"])
        self.assertEqual(meta["cv"]["resources"]["newer"], {"value": 1})
        self.assertEqual(json.loads(fake.strings["ranks:latest"])["manbo"]["dramas"]["600"]["danmaku_uid_count"], 0)

    def test_fresh_source_read_failure_never_writes(self):
        fake, payloads, _ = self.seed()
        fake.strings.pop("ranks:latest")
        with self.assertRaisesRegex(RuntimeError, "snapshot is missing"):
            self.publish(fake, payloads)
        self.assertFalse(any(c[0] in ("EVAL", "HSET", "SET") for c in fake.commands))


class QueueDramaIdValidationTests(unittest.TestCase):
    def test_atomic_append_filters_invalid_inputs_and_cleans_existing_values_in_lua(self) -> None:
        upstash = Mock(return_value='{"missevan":["100"],"manbo":["200"]}')
        with patch.object(fetch_rank_data, "upstash_request", upstash), patch("builtins.print"):
            fetch_rank_data.append_new_drama_ids_atomic(["100", "bad"], ["200", "drama-1"])

        command = upstash.call_args.args[0]
        self.assertEqual(json.loads(command[-2]), ["100"])
        self.assertEqual(json.loads(command[-1]), ["200"])
        self.assertIn('string.match(text, "^%d+$")', command[1])


class ManboDanmakuStabilityTests(unittest.TestCase):
    def test_zero_online_sets_succeed_without_pages_or_retries_in_all_refresh_modes(self):
        benchmark = fetch_rank_data.fetch_manbo_paid_danmaku_benchmark
        for mode in ("daily", "only-danmaku", "repair"):
            for count in (0, "0"):
                for lists in ({}, {"setRespList": None}, {"setRespList": []}):
                    with self.subTest(mode=mode, count=count, lists=lists):
                        body = {"title": "drama", "category": 1, "onlineSetCount": count, **lists}
                        requester = Mock(return_value={"code": 200, "data": body})
                        store = {"manbo": {"dramas": {"600": {"danmaku_uid_count": None}}}}

                        def fetch_benchmark(drama_id, **kwargs):
                            kwargs["request_json"] = requester
                            return benchmark(drama_id, **kwargs)

                        with (
                            patch.object(fetch_rank_data, "request_manbo_json", requester),
                            patch.object(fetch_rank_data, "fetch_manbo_paid_danmaku_benchmark", side_effect=fetch_benchmark),
                            patch.object(fetch_rank_data, "save_json"),
                            patch.object(fetch_rank_data, "collect_null_danmaku_ids_from_layers", return_value=({"600"}, {"600": ["latest", "trend"]}, {})),
                            patch.object(fetch_rank_data, "write_repaired_danmaku_layers") as write_layers,
                            patch("builtins.print"),
                        ):
                            if mode == "daily":
                                fetch_rank_data.fetch_manbo_drama_details({"600"}, store, skip_danmaku=False)
                            elif mode == "only-danmaku":
                                fetch_rank_data.fetch_manbo_danmaku_details({"600"}, store, force=True)
                            else:
                                result = fetch_rank_data.repair_null_danmaku_for_platform("manbo", "2026-11-23")
                        self.assertEqual(requester.call_count, 2 if mode == "daily" else 1)
                        self.assertTrue(all("drama/detail" in call.args[0] or "/dramaDetail" in call.args[0]
                                            for call in requester.call_args_list))
                        if mode == "repair":
                            self.assertEqual(result["repaired"], {"600": 0})
                            self.assertEqual(result["failed"], [])
                            write_layers.assert_called_once_with("manbo", "2026-11-23", {"600": 0}, {})
                        else:
                            entry = store["manbo"]["dramas"]["600"]
                            self.assertEqual(entry["danmaku_uid_count"], 0)
                            self.assertEqual(entry["PaidEpisodesCount"], 0)

    def test_manbo_web_api_prefers_current_host(self) -> None:
        request_json = Mock(return_value={"code": 200, "data": {}})

        result = fetch_rank_data.request_manbo_web_json(
            "/web_manbo/example?value=1",
            request_json=request_json,
        )

        self.assertEqual(result["code"], 200)
        request_json.assert_called_once_with(
            "https://manbo.kilaaudio.com/web_manbo/example?value=1"
        )

    def test_manbo_web_api_never_requests_retired_host(self) -> None:
        self.assertIn("https://www.kilamanbo.com", fetch_rank_data.MANBO_WEB_API_BASE_URLS)
        for response in (
            RuntimeError("current host unavailable"),
            {"code": 400, "msg": "bad request", "data": {}},
            {"code": 200, "data": {}},
        ):
            with self.subTest(response=response):
                requester = Mock(side_effect=[response])
                with self.assertRaisesRegex(RuntimeError, "Manbo Web API failed"):
                    fetch_rank_data.request_manbo_web_json(
                        "/web_manbo/getDanmaKuPgList?pageSize=200&dramaSetId=1&pageNo=1",
                        request_json=requester,
                    )
                requester.assert_called_once_with(
                    "https://manbo.kilaaudio.com/web_manbo/getDanmaKuPgList?pageSize=200&dramaSetId=1&pageNo=1"
                )

    def test_manbo_drama_detail_accepts_all_compatible_set_list_fields(self) -> None:
        for field in ("radioDramaSetRespList", "dramaSetRespList", "sets"):
            with self.subTest(field=field):
                requester = Mock(
                    return_value={"code": 200, "data": {field: [{"setId": "set-1"}]}}
                )

                result = fetch_rank_data.request_manbo_web_json(
                    "/web_manbo/dramaDetail?dramaId=1",
                    request_json=requester,
                )

                self.assertEqual(
                    fetch_rank_data._extract_manbo_set_list(result["data"]),
                    [{"setId": "set-1"}],
                )
                requester.assert_called_once_with(
                    "https://manbo.kilaaudio.com/web_manbo/dramaDetail?dramaId=1"
                )

    def _manbo_page_requester(self, pages: dict[tuple[str, int], dict]):
        def request_json(url: str) -> dict:
            query = parse_qs(urlparse(url).query)
            set_id = query["dramaSetId"][0]
            page_no = int(query["pageNo"][0])
            return pages[(set_id, page_no)]

        return request_json

    def test_manbo_global_dedupe_matches_set_level_dedupe(self) -> None:
        pages = {
            ("set-a", 1): {"data": {"count": 3, "list": [{"eid": "1"}, {"eid": "2"}]}},
            ("set-a", 2): {"data": {"count": 3, "list": [{"eid": "3"}]}},
            ("set-b", 1): {"data": {"count": 2, "list": [{"eid": "2"}, {"eid": "4"}]}},
        }

        result = fetch_rank_data.fetch_manbo_paid_danmaku_benchmark(
            "drama-1",
            request_json=self._manbo_page_requester(pages),
            paid_set_id_loader=lambda *_args, **_kwargs: ["set-a", "set-b"],
            page_size=2,
            page_concurrency=4,
        )

        self.assertEqual(result["failed_page_count"], 0)
        self.assertEqual(result["unique_user_count"], 4)
        self.assertEqual(result["total_danmaku"], 5)

    def test_manbo_missing_page_is_retryable_failure(self) -> None:
        pages = {
            ("set-a", 1): {"data": {"count": 5, "list": [{"eid": "1"}, {"eid": "2"}]}},
            ("set-a", 2): {"data": {"count": 5, "list": [{"eid": "3"}, {"eid": "4"}]}},
            ("set-a", 3): {"data": {"count": 5, "list": []}},
        }

        result = fetch_rank_data.fetch_manbo_paid_danmaku_benchmark(
            "drama-1",
            request_json=self._manbo_page_requester(pages),
            paid_set_id_loader=lambda *_args, **_kwargs: ["set-a"],
            page_size=2,
            page_concurrency=4,
            short_page_retry_delay=0,
        )

        self.assertEqual(result["unique_user_count"], 4)
        self.assertEqual(result["failed_page_count"], 1)
        self.assertIn("incomplete", result["failed_pages"][0]["error"])

    def test_manbo_short_successful_pages_are_retryable_failure(self) -> None:
        pages = {
            ("set-a", 1): {"data": {"count": 4, "list": [{"eid": "1"}, {"eid": "2"}]}},
            ("set-a", 2): {"data": {"count": 4, "list": [{"eid": "3"}]}},
        }

        result = fetch_rank_data.fetch_manbo_paid_danmaku_benchmark(
            "drama-1",
            request_json=self._manbo_page_requester(pages),
            paid_set_id_loader=lambda *_args, **_kwargs: ["set-a"],
            page_size=2,
            page_concurrency=4,
            short_page_retry_delay=0,
        )

        self.assertEqual(result["failed_page_count"], 1)
        self.assertIn("incomplete", result["failed_pages"][0]["error"])

    def test_manbo_short_page_is_retried_before_marking_failure(self) -> None:
        calls: dict[tuple[str, int], int] = {}

        def request_json(url: str) -> dict:
            query = parse_qs(urlparse(url).query)
            set_id = query["dramaSetId"][0]
            page_no = int(query["pageNo"][0])
            key = (set_id, page_no)
            calls[key] = calls.get(key, 0) + 1
            if key == ("set-a", 2) and calls[key] == 1:
                return {"data": {"count": 4, "list": [{"eid": "3"}]}}
            pages = {
                ("set-a", 1): {"data": {"count": 4, "list": [{"eid": "1"}, {"eid": "2"}]}},
                ("set-a", 2): {"data": {"count": 4, "list": [{"eid": "3"}, {"eid": "4"}]}},
            }
            return pages[key]

        result = fetch_rank_data.fetch_manbo_paid_danmaku_benchmark(
            "drama-1",
            request_json=request_json,
            paid_set_id_loader=lambda *_args, **_kwargs: ["set-a"],
            page_size=2,
            page_concurrency=4,
            retry_delay=0,
            short_page_retry_delay=0,
        )

        self.assertEqual(result["failed_page_count"], 0)
        self.assertEqual(result["unique_user_count"], 4)
        self.assertEqual(result["fetched_danmaku"], 4)
        self.assertEqual(calls[("set-a", 2)], 2)

    def test_manbo_short_page_retry_only_refetches_short_page(self) -> None:
        calls: dict[tuple[str, int], int] = {}

        def request_json(url: str) -> dict:
            query = parse_qs(urlparse(url).query)
            set_id = query["dramaSetId"][0]
            page_no = int(query["pageNo"][0])
            key = (set_id, page_no)
            calls[key] = calls.get(key, 0) + 1
            if key == ("set-a", 2) and calls[key] == 1:
                return {"data": {"count": 6, "list": [{"eid": "3"}]}}
            pages = {
                ("set-a", 1): {"data": {"count": 6, "list": [{"eid": "1"}, {"eid": "2"}]}},
                ("set-a", 2): {"data": {"count": 6, "list": [{"eid": "3"}, {"eid": "4"}]}},
                ("set-a", 3): {"data": {"count": 6, "list": [{"eid": "5"}, {"eid": "6"}]}},
            }
            return pages[key]

        result = fetch_rank_data.fetch_manbo_paid_danmaku_benchmark(
            "drama-1",
            request_json=request_json,
            paid_set_id_loader=lambda *_args, **_kwargs: ["set-a"],
            page_size=2,
            page_concurrency=4,
            retry_delay=0,
            short_page_retry_delay=0,
        )

        self.assertEqual(result["failed_page_count"], 0)
        self.assertEqual(result["unique_user_count"], 6)
        self.assertEqual(calls[("set-a", 1)], 1)
        self.assertEqual(calls[("set-a", 2)], 2)
        self.assertEqual(calls[("set-a", 3)], 1)

    def test_manbo_persistent_short_page_reports_page_and_counts(self) -> None:
        pages = {
            ("set-a", 1): {"data": {"count": 4, "list": [{"eid": "1"}, {"eid": "2"}]}},
            ("set-a", 2): {"data": {"count": 4, "list": [{"eid": "3"}]}},
        }

        result = fetch_rank_data.fetch_manbo_paid_danmaku_benchmark(
            "drama-1",
            request_json=self._manbo_page_requester(pages),
            paid_set_id_loader=lambda *_args, **_kwargs: ["set-a"],
            page_size=2,
            page_concurrency=4,
            retry_delay=0,
            short_page_retry_delay=0,
        )

        self.assertEqual(result["failed_page_count"], 1)
        failure = result["failed_pages"][0]
        self.assertEqual(failure["set_id"], "set-a")
        self.assertEqual(failure["page_no"], 2)
        self.assertEqual(failure["expected_entries"], 2)
        self.assertEqual(failure["actual_entries"], 1)

    def test_manbo_short_page_uses_first_page_total_when_later_count_drops(self) -> None:
        pages = {
            ("set-a", 1): {"data": {"count": 4, "list": [{"eid": "1"}, {"eid": "2"}]}},
            ("set-a", 2): {"data": {"count": 2, "list": []}},
        }

        result = fetch_rank_data.fetch_manbo_paid_danmaku_benchmark(
            "drama-1",
            request_json=self._manbo_page_requester(pages),
            paid_set_id_loader=lambda *_args, **_kwargs: ["set-a"],
            page_size=2,
            page_concurrency=4,
            retry_delay=0,
            short_page_retry_delay=0,
        )

        self.assertEqual(result["failed_page_count"], 1)
        failure = result["failed_pages"][0]
        self.assertEqual(failure["set_id"], "set-a")
        self.assertEqual(failure["page_no"], 2)
        self.assertEqual(failure["expected_entries"], 2)
        self.assertEqual(failure["actual_entries"], 0)

    def test_manbo_low_value_over_two_percent_uses_existing_retry_path(self) -> None:
        store = {
            "manbo": {
                "dramas": {
                    "600": {"danmaku_uid_count": 600, "fetched_at": "old"},
                }
            }
        }

        with (
            patch.object(fetch_rank_data, "_fetch_one_manbo"),
            patch.object(fetch_rank_data, "fetch_one_manbo_danmaku_count", side_effect=[("600", 587), ("600", 601)]) as fetch_count,
            patch.object(fetch_rank_data, "save_json"),
            patch("builtins.print"),
        ):
            fetch_rank_data.fetch_manbo_drama_details({"600"}, store, skip_danmaku=False, danmaku_ids={"600"})

        self.assertEqual(fetch_count.call_count, 2)
        self.assertEqual(store["manbo"]["dramas"]["600"]["danmaku_uid_count"], 601)

    def test_manbo_retry_keeps_complete_pages_and_discovers_failed_set_pages(self) -> None:
        progress = {}
        loader = Mock(return_value=["set-a", "set-b"])
        pages = {
            ("set-a", 1): {"data": {"count": 3, "list": [{"eid": "1"}, {"eid": "2"}]}},
            ("set-a", 2): {"data": {"count": 3, "list": [{"eid": "3"}]}},
            ("set-b", 1): {"data": {"count": 3, "list": [{"eid": "2"}, {"eid": "4"}]}},
            ("set-b", 2): {"data": {"count": 3, "list": [{"eid": "5"}]}},
        }
        calls = {}

        def requester(url):
            query = parse_qs(urlparse(url).query)
            key = (query["dramaSetId"][0], int(query["pageNo"][0]))
            calls[key] = calls.get(key, 0) + 1
            if key == ("set-a", 1) and calls[key] <= 3:
                raise requests.exceptions.ConnectTimeout("temporary")
            return pages[key]

        def fetch():
            return fetch_rank_data.fetch_manbo_paid_danmaku_benchmark(
                "600", request_json=requester, paid_set_id_loader=loader,
                page_size=2, retry_delay=0, progress=progress,
            )

        first = fetch()
        self.assertGreater(first["failed_page_count"], 0)
        self.assertEqual(first["fetched_pages"], 2)
        self.assertNotIn(("set-a", 2), calls)
        second = fetch()
        self.assertEqual(second["failed_page_count"], 0)
        self.assertEqual(second["fetched_pages"], 4)
        self.assertEqual(second["fetched_danmaku"], 6)
        self.assertEqual(second["unique_user_count"], 5)
        self.assertEqual(calls, {("set-a", 1): 4, ("set-a", 2): 1, ("set-b", 1): 1, ("set-b", 2): 1})
        loader.assert_called_once()

    def test_manbo_retry_replaces_short_page_without_double_counting_or_lowering_total(self) -> None:
        progress = {}
        calls = {}

        def requester(url):
            page = int(parse_qs(urlparse(url).query)["pageNo"][0])
            calls[page] = calls.get(page, 0) + 1
            if page == 1:
                return {"data": {"count": 4, "list": [{"eid": "1"}, {"eid": "2"}]}}
            if calls[page] == 1:
                return {"data": {"count": 4, "list": [{"eid": "partial-only"}]}}
            if calls[page] == 2:
                return {"data": {"count": 2, "list": []}}
            return {"data": {"count": 4, "list": [{"eid": "2"}, {"eid": "3"}]}}

        def fetch():
            return fetch_rank_data.fetch_manbo_paid_danmaku_benchmark(
                "600", request_json=requester,
                paid_set_id_loader=lambda *_args, **_kwargs: ["set-a"],
                page_size=2, short_page_retries=1, progress=progress,
            )

        self.assertGreater(fetch()["failed_page_count"], 0)
        second = fetch()
        self.assertGreater(second["failed_page_count"], 0)
        self.assertEqual(second["total_danmaku"], 4)
        self.assertEqual(second["failed_pages"][0]["expected_entries"], 2)
        third = fetch()
        self.assertEqual(third["failed_page_count"], 0)
        self.assertEqual(third["fetched_danmaku"], 4)
        self.assertEqual(third["unique_user_count"], 3)
        self.assertEqual(calls, {1: 1, 2: 3})

    def test_manbo_retry_of_short_first_page_preserves_original_total(self) -> None:
        progress = {}
        requester = Mock(side_effect=[
            {"data": {"count": 4, "list": [{"eid": "partial"}]}},
            {"data": {"count": 4, "list": [{"eid": "3"}, {"eid": "4"}]}},
            {"data": {"count": 0, "list": []}},
        ])
        for _ in range(2):
            result = fetch_rank_data.fetch_manbo_paid_danmaku_benchmark(
                "600", request_json=requester,
                paid_set_id_loader=lambda *_args, **_kwargs: ["set-a"],
                page_size=2, short_page_retries=1, progress=progress,
            )
            self.assertGreater(result["failed_page_count"], 0)
        self.assertEqual(result["total_danmaku"], 4)
        self.assertEqual(requester.call_count, 3)
        self.assertEqual(result["failed_pages"][0]["page_no"], 1)
        self.assertEqual(result["failed_pages"][0]["expected_entries"], 2)

    def test_manbo_page_progress_is_shared_by_all_refresh_entry_points(self) -> None:
        benchmark = fetch_rank_data.fetch_manbo_paid_danmaku_benchmark
        for mode in ("daily", "only-danmaku", "repair"):
            for persistent_failure in (False, True):
                with self.subTest(mode=mode, persistent_failure=persistent_failure):
                    calls = {}
                    loader = Mock(return_value=["set-a"])

                    def requester(url):
                        page = int(parse_qs(urlparse(url).query)["pageNo"][0])
                        calls[page] = calls.get(page, 0) + 1
                        if page == 2 and (persistent_failure or calls[page] <= 3):
                            raise requests.exceptions.ReadTimeout("temporary")
                        entries = [{"eid": "1"}, {"eid": "2"}] if page == 1 else [{"eid": "2"}]
                        return {"data": {"count": 3, "list": entries}}

                    def fetch_benchmark(drama_id, **kwargs):
                        kwargs.update(
                            request_json=requester, paid_set_id_loader=loader,
                            page_size=2, retry_delay=0,
                        )
                        return benchmark(drama_id, **kwargs)

                    store = {"manbo": {"dramas": {"600": {"danmaku_uid_count": None}}}}
                    with (
                        patch.object(fetch_rank_data, "fetch_manbo_paid_danmaku_benchmark", side_effect=fetch_benchmark),
                        patch.object(fetch_rank_data, "_fetch_one_manbo"),
                        patch.object(fetch_rank_data, "save_json"),
                        patch.object(fetch_rank_data, "collect_null_danmaku_ids_from_layers", return_value=({"600"}, {"600": ["latest"]}, {})),
                        patch.object(fetch_rank_data, "write_repaired_danmaku_layers") as write_layers,
                        patch("builtins.print"),
                    ):
                        if mode == "daily":
                            fetch_rank_data.fetch_manbo_drama_details({"600"}, store, skip_danmaku=False)
                        elif mode == "only-danmaku":
                            fetch_rank_data.fetch_manbo_danmaku_details({"600"}, store, force=True)
                        else:
                            result = fetch_rank_data.repair_null_danmaku_for_platform("manbo", "2026-10-18")
                    self.assertEqual(calls[1], 1)
                    self.assertEqual(calls[2], 12 if persistent_failure else 4)
                    loader.assert_called_once()
                    if mode == "repair":
                        self.assertEqual(result["repaired"], {} if persistent_failure else {"600": 2})
                        self.assertEqual(result["failed"], ["600"] if persistent_failure else [])
                        self.assertEqual(write_layers.call_count, 0 if persistent_failure else 1)
                    else:
                        self.assertEqual(store["manbo"]["dramas"]["600"]["danmaku_uid_count"], None if persistent_failure else 2)
                        self.assertEqual(store["manbo"]["dramas"]["600"]["PaidEpisodesCount"], 1)

    def test_manbo_low_value_within_two_percent_is_allowed(self) -> None:
        store = {
            "manbo": {
                "dramas": {
                    "600": {"danmaku_uid_count": 600, "fetched_at": "old"},
                }
            }
        }

        with (
            patch.object(fetch_rank_data, "_fetch_one_manbo"),
            patch.object(fetch_rank_data, "fetch_one_manbo_danmaku_count", return_value=("600", 590)) as fetch_count,
            patch.object(fetch_rank_data, "save_json"),
            patch("builtins.print"),
        ):
            fetch_rank_data.fetch_manbo_drama_details({"600"}, store, skip_danmaku=False, danmaku_ids={"600"})

        self.assertEqual(fetch_count.call_count, 1)
        self.assertEqual(store["manbo"]["dramas"]["600"]["danmaku_uid_count"], 590)


class MissevanDanmakuLoggingTests(unittest.TestCase):
    def test_missevan_danmaku_logs_paid_sound_summary_on_failure(self) -> None:
        episodes = [
            {"need_pay": True, "sound_id": "100"},
            {"price": 1, "sound_id": "200"},
        ]
        entry = {}

        class Response:
            def __init__(self, text: str, fail: bool = False) -> None:
                self.text = text
                self.fail = fail

            def raise_for_status(self) -> None:
                if self.fail:
                    raise RuntimeError("boom")

        def fake_get(url: str, **_kwargs) -> Response:
            if "soundid=200" in url:
                return Response("", fail=True)
            return Response('<d p="0,0,0,0,0,0,u1"></d>')

        with (
            patch.object(fetch_rank_data.requests, "get", side_effect=fake_get),
            patch.object(fetch_rank_data.time, "sleep"),
            patch("builtins.print") as print_mock,
        ):
            with self.assertRaises(fetch_rank_data.DanmakuRefreshError):
                fetch_rank_data._fetch_missevan_danmaku(None, episodes, entry)

        printed = "\n".join(str(call.args[0]) for call in print_mock.call_args_list if call.args)
        self.assertIn("paid_sounds=2", printed)
        self.assertIn("success=1", printed)
        self.assertIn("failed=1", printed)
        self.assertIn("unique_users=1", printed)


class TargetCatalogAdmissionTests(unittest.TestCase):
    def test_missevan_retry_preserves_successful_metrics_when_sources_lack_values(self) -> None:
        captured_at = "2026-09-29T02:00:00+00:00"
        fields = ("view_count", "reward_num", "reward_total", "subscription_num")
        for retry_kind in ("missing", "null", "no-episodes", "zero"):
            with self.subTest(retry_kind=retry_kind):
                entry = {}
                def responses(kind):
                    value = None if kind == "null" else (0 if kind == "zero" else 123)
                    drama = {"name": "广播剧", "catalog": 89}
                    reward = {}
                    ranks = {}
                    sound = {}
                    if kind != "missing":
                        drama["view_count"] = value
                        reward["reward_num"] = value
                        ranks["list"] = None if value is None else ([] if value == 0 else [{"coin": value}])
                        sound["subscription_num"] = value
                    episodes = [] if kind == "no-episodes" else [{"sound_id": "1"}]
                    return [
                        {"info": {"drama": drama, "episodes": {"episode": episodes}}},
                        {"info": reward}, {"info": ranks}, {"info": {"drama": sound}},
                    ][:3 if kind == "no-episodes" else 4]
                requester = Mock()
                with patch.object(fetch_rank_data, "now_iso", return_value=captured_at):
                    requester.request_json.side_effect = responses("success")
                    fetch_rank_data._fetch_one_missevan(requester, "1", entry, skip_danmaku=True, clear_danmaku_on_skip=False)
                    requester.request_json.side_effect = responses(retry_kind)
                    fetch_rank_data._fetch_one_missevan(requester, "1", entry, skip_danmaku=True, clear_danmaku_on_skip=False)
                store = {
                    "_meta": {"_metric_capture_started_at": "2026-09-29T01:00:00+00:00"},
                    "missevan": {"dramas": {"1": entry}},
                }
                metrics = fetch_rank_data._build_metric_payload(store, "missevan", "2026-09-29", "2026-09-29T03:00:00+00:00")["dramas"]["1"]
                self.assertEqual({field: metrics[field] for field in fields}, {
                    field: 0 if retry_kind == "zero" else 123 for field in fields
                })

    def test_manbo_retry_preserves_successful_metrics_when_sources_lack_values(self) -> None:
        captured_at = "2026-09-29T02:00:00+00:00"
        for vip_free in (0, 1):
            for retry_kind in ("missing", "null", "zero"):
                with self.subTest(vip_free=vip_free, retry_kind=retry_kind):
                    pay_field = "memberListenCount" if vip_free else "payCount"
                    body = {"category": 1, "title": "广播剧", "vipFree": vip_free}
                    success = {**body, "watchCount": 123, "favoriteCount": 123, pay_field: 123,
                               "radioDramaRankResp": {"totalDiamond": 123}}
                    retry = dict(body)
                    if retry_kind != "missing":
                        value = None if retry_kind == "null" else 0
                        retry.update({"watchCount": value, "favoriteCount": value, pay_field: value,
                                      "radioDramaRankResp": {"totalDiamond": value}})
                    entry = {}
                    with (
                        patch.object(fetch_rank_data, "request_manbo_json", side_effect=[{"data": success}, {"data": retry}]),
                        patch.object(fetch_rank_data, "now_iso", return_value=captured_at),
                    ):
                        fetch_rank_data._fetch_one_manbo("1", entry)
                        fetch_rank_data._fetch_one_manbo("1", entry)
                    store = {
                        "_meta": {"_metric_capture_started_at": "2026-09-29T01:00:00+00:00"},
                        "manbo": {"dramas": {"1": entry}},
                    }
                    metrics = fetch_rank_data._build_metric_payload(store, "manbo", "2026-09-29", "2026-09-29T03:00:00+00:00")["dramas"]["1"]
                    fields = ("view_count", "favorite_count", "pay_count", "diamond_value")
                    self.assertEqual({field: metrics[field] for field in fields}, {
                        field: 0 if retry_kind == "zero" else 123 for field in fields
                    })

    def test_failed_missevan_detail_does_not_make_cached_metrics_fresh(self) -> None:
        class FailedRequester:
            def request_json(self, _url: str) -> dict:
                raise RuntimeError("detail unavailable")

        store = {
            "missevan": {
                "ranks": {},
                "dramas": {"1": {"name": "旧剧名", "view_count": 855745, "danmaku_uid_count": 20}},
            }
        }
        with patch.object(fetch_rank_data, "save_json"), patch("builtins.print"):
            fetch_rank_data.fetch_missevan_drama_details(
                FailedRequester(),
                {"1"},
                store,
                skip_danmaku=False,
                danmaku_ids={"1"},
            )

        metrics = fetch_rank_data._build_metric_payload(
            store,
            "missevan",
            "2026-09-29",
            "2026-09-29T03:00:00+00:00",
        )["dramas"]["1"]
        self.assertIsNone(metrics["view_count"])
        self.assertIsNone(metrics["danmaku_uid_count"])

    def test_missevan_detail_marks_each_metric_only_after_its_source_succeeds(self) -> None:
        class FakeRequester:
            def request_json(self, url: str) -> dict:
                if "getdrama?" in url:
                    return {
                        "info": {
                            "drama": {"name": "广播剧", "catalog": 89, "view_count": 123},
                            "episodes": {"episode": [{"sound_id": "1", "need_pay": 0}]},
                        }
                    }
                if "drama-reward-detail" in url:
                    raise RuntimeError("reward endpoint unavailable")
                if "user-reward-rank" in url:
                    return {"info": {"list": []}}
                if "getdramabysound" in url:
                    return {"info": {"drama": {"subscription_num": 456}}}
                raise AssertionError(url)

        entry = {
            "view_count": 10,
            "danmaku_uid_count": 20,
            "reward_num": 30,
            "reward_total": 40,
            "subscription_num": 50,
        }
        with patch.object(fetch_rank_data, "now_iso", return_value="2026-09-29T03:00:00+00:00"):
            fetch_rank_data._fetch_one_missevan(
                FakeRequester(),
                "1",
                entry,
                skip_danmaku=True,
                clear_danmaku_on_skip=False,
            )

        self.assertEqual(entry["view_count"], 123)
        self.assertEqual(entry["reward_num"], 30)
        self.assertEqual(entry["reward_total"], 0)
        self.assertEqual(entry["subscription_num"], 456)
        self.assertEqual(
            set(entry["_metric_fetched_at"]),
            {"view_count", "reward_total", "subscription_num", "PaidEpisodesCount"},
        )

    def test_manbo_detail_marks_only_metrics_returned_by_the_detail_response(self) -> None:
        entry = {
            "view_count": 10,
            "favorite_count": 20,
            "pay_count": 30,
            "diamond_value": 40,
        }
        payload = {
            "data": {
                "category": 1,
                "title": "广播剧",
                "watchCount": 123,
                "vipFree": 1,
                "memberListenCount": 456,
                "radioDramaRankResp": {},
            }
        }
        with (
            patch.object(fetch_rank_data, "request_manbo_json", return_value=payload),
            patch.object(fetch_rank_data, "now_iso", return_value="2026-09-29T03:00:00+00:00"),
        ):
            fetch_rank_data._fetch_one_manbo("1", entry)

        self.assertEqual(entry["view_count"], 123)
        self.assertEqual(entry["pay_count"], 456)
        self.assertEqual(set(entry["_metric_fetched_at"]), {"view_count", "pay_count"})

    def test_successful_empty_missevan_danmaku_is_a_fresh_zero(self) -> None:
        entry = {}
        fetch_rank_data._fetch_missevan_danmaku(None, [], entry)

        self.assertEqual(entry["danmaku_uid_count"], 0)
        self.assertIn("danmaku_uid_count", entry["_metric_fetched_at"])

    def test_manbo_detail_rejects_empty_title(self) -> None:
        with patch.object(fetch_rank_data, "request_manbo_json", return_value={"data": {"category": 1, "title": ""}}):
            with self.assertRaisesRegex(fetch_rank_data.RejectedDramaRecord, "empty title"):
                fetch_rank_data._fetch_one_manbo("200", {})

    def test_manbo_detail_rejects_podcast(self) -> None:
        payload = {"data": {"category": 4, "title": "播客"}}
        with patch.object(fetch_rank_data, "request_manbo_json", return_value=payload):
            with self.assertRaisesRegex(fetch_rank_data.RejectedDramaRecord, "non-target catalog=4"):
                fetch_rank_data._fetch_one_manbo("200", {})

    def test_manbo_detail_accepts_supported_catalog(self) -> None:
        entry = {}
        payload = {"data": {"category": 1, "title": "广播剧", "watchCount": 1}}
        with (
            patch.object(fetch_rank_data, "request_manbo_json", return_value=payload),
            patch.object(fetch_rank_data, "now_iso", return_value="2026-07-22T00:00:00+00:00"),
        ):
            fetch_rank_data._fetch_one_manbo("200", entry)

        self.assertEqual(entry["name"], "广播剧")


class PaidEpisodesCountTests(unittest.TestCase):
    captured_at = "2026-11-17T00:10:00+00:00"

    def test_zero_online_sets_are_accepted_by_app_fallback(self):
        for count in (0, "0"):
            with self.subTest(count=count):
                requester = Mock(side_effect=[
                    requests.exceptions.ReadTimeout("Web detail unavailable"),
                    {"b": {"onlineSetCount": count}},
                ])
                entry = {"PaidEpisodesCount": 5}
                with patch("builtins.print"):
                    result = fetch_rank_data.fetch_one_manbo_danmaku_count(
                        "600", request_json=requester, entry=entry,
                    )
                self.assertEqual(result, ("600", 0))
                self.assertEqual(entry["PaidEpisodesCount"], 0)
                self.assertEqual(requester.call_count, 2)

    def test_zero_online_sets_refresh_detail_count_when_danmaku_is_skipped(self):
        entry = {"PaidEpisodesCount": 5}
        with (
            patch.object(fetch_rank_data, "request_manbo_json", return_value={"b": {
                "title": "drama", "category": 1, "onlineSetCount": 0,
            }}),
            patch.object(fetch_rank_data, "now_iso", return_value=self.captured_at),
        ):
            fetch_rank_data._fetch_one_manbo("600", entry)
        self.assertEqual(entry["PaidEpisodesCount"], 0)
        self.assertEqual(entry["_metric_fetched_at"]["PaidEpisodesCount"], self.captured_at)

    def test_missing_sets_with_nonzero_or_invalid_online_count_still_fail(self):
        for count in (None, 1, "1", -1, False, True, "", "invalid", 0.0, [], {}):
            with self.subTest(count=count):
                requester = Mock(return_value={"code": 200, "data": {"onlineSetCount": count}})
                entry = {"PaidEpisodesCount": 5}
                with self.assertRaisesRegex(RuntimeError, "supported set list"):
                    fetch_rank_data.fetch_one_manbo_danmaku_count("600", request_json=requester, entry=entry)
                self.assertEqual(entry, {"PaidEpisodesCount": 5})
                self.assertEqual(requester.call_count, 2)

    def test_zero_online_count_does_not_hide_malformed_set_lists(self):
        for field in fetch_rank_data.MANBO_SET_LIST_FIELDS:
            for malformed in ({}, "invalid", 0, False):
                with self.subTest(field=field, malformed=malformed):
                    requester = Mock(return_value={"code": 200, "data": {"onlineSetCount": 0, field: malformed}})
                    with self.assertRaisesRegex(RuntimeError, "supported set list"):
                        fetch_rank_data.fetch_manbo_paid_set_ids("600", request_json=requester)

    def test_zero_online_count_does_not_hide_web_business_failure(self):
        requester = Mock(return_value={"code": 403, "msg": "forbidden", "data": {"onlineSetCount": 0}})
        with self.assertRaisesRegex(RuntimeError, "business failure"):
            fetch_rank_data.request_manbo_web_json("/web_manbo/dramaDetail?dramaId=600", request_json=requester)

    def test_zero_online_count_does_not_override_returned_paid_sets(self):
        requester = Mock(return_value={"code": 200, "data": {
            "onlineSetCount": 0, "setRespList": [{"setId": "paid", "payType": 1}],
        }})
        self.assertEqual(fetch_rank_data.fetch_manbo_paid_set_ids("600", request_json=requester), ["paid"])

    def test_missevan_paid_episodes_with_empty_danmaku_are_not_zero_episodes(self):
        episodes = [
            {"sound_id": "101", "need_pay": 0},
            {"sound_id": "102", "need_pay": 1},
            {"sound_id": "103", "need_pay": "1", "vip": 2},
            {"sound_id": "104", "price": 10},
            {"sound_id": "102", "need_pay": True},
        ]
        entry = {}
        with (
            patch.object(fetch_rank_data.requests, "get", return_value=Mock(text="<i></i>")) as get,
            patch.object(fetch_rank_data.time, "sleep"),
            patch("builtins.print"),
        ):
            fetch_rank_data._fetch_missevan_danmaku(None, episodes, entry)
        self.assertEqual(entry["PaidEpisodesCount"], 3)
        self.assertEqual(entry["danmaku_uid_count"], 0)
        self.assertEqual(get.call_count, 3)

    def test_missevan_missing_list_is_unknown_but_explicit_empty_list_is_zero(self):
        entry = {}
        with self.assertRaises(fetch_rank_data.DanmakuRefreshError):
            fetch_rank_data._fetch_missevan_danmaku(None, None, entry)
        self.assertIsNone(entry["PaidEpisodesCount"])
        self.assertIsNone(entry["danmaku_uid_count"])
        with patch("builtins.print"):
            fetch_rank_data._fetch_missevan_danmaku(None, [], entry)
        self.assertEqual(entry["PaidEpisodesCount"], 0)
        self.assertEqual(entry["danmaku_uid_count"], 0)
        self.assertNotIn("_danmaku_uid_unavailable_at", entry)

    def test_missevan_danmaku_repair_uses_upstash_only_on_403(self):
        for status, paid_ids, accepted in (
            (200, ["99"], True),
            (403, ["102"], True),
            (403, [], True),
            (403, None, False),
            (403, ["102", "invalid"], False),
            (404, ["102"], False),
        ):
            with self.subTest(status=status, paid_ids=paid_ids):
                requester = Mock()
                if status == 200:
                    requester.request_json.return_value = {
                        "info": {"episodes": {"episode": [{"sound_id": "101", "need_pay": 1}]}}
                    }
                else:
                    response = requests.Response()
                    response.status_code = status
                    requester.request_json.side_effect = requests.HTTPError(response=response)
                node = {} if paid_ids is None else {"paidSoundIds": paid_ids}
                with (
                    patch.object(fetch_rank_data, "_load_upstash_json", return_value={"361": node}) as load_library,
                    patch.object(fetch_rank_data.requests, "get",
                                 return_value=Mock(text='<i><d p="0,0,0,0,0,0,u1"/></i>')) as get,
                    patch.object(fetch_rank_data.time, "sleep"),
                    patch("builtins.print"),
                ):
                    if accepted:
                        expected_count = 0 if paid_ids == [] else 1
                        self.assertEqual(
                            fetch_rank_data.fetch_one_missevan_danmaku_count("361", requester),
                            ("361", expected_count),
                        )
                        if expected_count:
                            sound_id = "101" if status == 200 else "102"
                            self.assertEqual(get.call_args.args[0], f"https://www.missevan.com/sound/getdm?soundid={sound_id}")
                        else:
                            get.assert_not_called()
                    else:
                        with self.assertRaises(requests.HTTPError):
                            fetch_rank_data.fetch_one_missevan_danmaku_count("361", requester)
                        get.assert_not_called()

                requester.request_json.assert_called_once_with("https://www.missevan.com/dramaapi/getdrama?drama_id=361")
                self.assertEqual(load_library.call_count, int(status == 403))

    def test_only_danmaku_retries_unknown_payment_and_preserves_missing_counts(self):
        store = {"missevan": {"dramas": {
            "361": {"PaidEpisodesCount": None, "danmaku_uid_count": None},
            "362": {"PaidEpisodesCount": None, "danmaku_uid_count": None},
        }}}
        requester = Mock()
        requests_by_id = {"361": 0, "362": 0}

        def request_detail(url):
            drama_id = url.rsplit("=", 1)[1]
            requests_by_id[drama_id] += 1
            episode = {"sound_id": "1", "price": 0.0}
            if drama_id == "362" and requests_by_id[drama_id] == 2:
                episode["need_pay"] = 0
            return {"info": {"episodes": {"episode": [episode]}}}

        requester.request_json.side_effect = request_detail
        with (
            patch.object(fetch_rank_data, "MissevanRequester", return_value=requester),
            patch.object(fetch_rank_data.requests, "get") as get,
            patch.object(fetch_rank_data, "save_json"),
            patch("builtins.print"),
        ):
            fetch_rank_data.only_danmaku_mode(store, force=True, do_missevan=True, do_manbo=False)

        self.assertEqual(requests_by_id, {"361": 1 + fetch_rank_data.DANMAKU_DRAMA_RETRY_ATTEMPTS, "362": 2})
        unresolved = store["missevan"]["dramas"]["361"]
        resolved = store["missevan"]["dramas"]["362"]
        self.assertIsNone(unresolved["PaidEpisodesCount"])
        self.assertIsNone(unresolved["danmaku_uid_count"])
        self.assertEqual(resolved["PaidEpisodesCount"], 0)
        self.assertEqual(resolved["danmaku_uid_count"], 0)
        self.assertNotIn("_danmaku_uid_unavailable_at", resolved)
        get.assert_not_called()

    def test_missevan_detail_counts_episodes_when_danmaku_is_skipped(self):
        requester = Mock()
        requester.request_json.return_value = {"info": {
            "drama": {"name": "member drama", "catalog": 89},
            "episodes": {"episode": [{"sound_id": "102", "need_pay": 1}]},
        }}
        entry = {"danmaku_uid_count": "无需抓取"}
        with patch.object(fetch_rank_data.requests, "get") as get:
            fetch_rank_data._fetch_one_missevan(
                requester, "97187", entry, skip_danmaku=True, clear_danmaku_on_skip=False,
            )
        self.assertEqual(entry["PaidEpisodesCount"], 1)
        self.assertEqual(entry["danmaku_uid_count"], "无需抓取")
        get.assert_not_called()

    def test_missevan_detail_with_views_but_no_paid_sound_id_reports_null(self):
        requester = Mock()
        requester.request_json.side_effect = [
            {"info": {
                "drama": {"name": "付费作品", "catalog": 89, "view_count": 200},
                "episodes": {"episode": [{"need_pay": 1}]},
            }},
            {},
            {},
        ]
        entry = {"PaidEpisodesCount": 5, "danmaku_uid_count": 12}
        with patch.object(fetch_rank_data.requests, "get") as get:
            fetch_rank_data._fetch_one_missevan(
                requester, "97187", entry, skip_danmaku=False, clear_danmaku_on_skip=False,
            )
        self.assertEqual(entry["view_count"], 200)
        self.assertIsNone(entry["PaidEpisodesCount"])
        self.assertIsNone(entry["danmaku_uid_count"])
        get.assert_not_called()

    def test_daily_missevan_invalid_sound_ids_are_unknown_and_never_requested(self):
        for sound_id in (False, 0, "000", -1, 123.0, [], {"id": 123}, "abc"):
            with self.subTest(sound_id=sound_id):
                requester = Mock()
                requester.request_json.side_effect = [
                    {"info": {
                        "drama": {"name": "作品", "catalog": 89, "view_count": 200},
                        "episodes": {"episode": [{"sound_id": sound_id, "need_pay": 1}]},
                    }},
                    {},
                    {},
                ]
                entry = {"PaidEpisodesCount": 5, "danmaku_uid_count": 12}
                with patch.object(fetch_rank_data.requests, "get") as get:
                    fetch_rank_data._fetch_one_missevan(
                        requester, "361", entry, skip_danmaku=False, clear_danmaku_on_skip=False,
                    )

                self.assertEqual(entry["view_count"], 200)
                self.assertIsNone(entry["PaidEpisodesCount"])
                self.assertIsNone(entry["danmaku_uid_count"])
                self.assertEqual(requester.request_json.call_count, 3)
                get.assert_not_called()

    def test_manbo_detail_with_views_but_no_paid_set_id_reports_null(self):
        body = {"title": "付费作品", "category": 1, "watchCount": 200, "setRespList": [{"payType": 1}]}
        entry = {"PaidEpisodesCount": 5}
        with patch.object(fetch_rank_data, "request_manbo_json", return_value={"data": body}):
            fetch_rank_data._fetch_one_manbo("600", entry)

        self.assertEqual(entry["view_count"], 200)
        self.assertIsNone(entry["PaidEpisodesCount"])
        with self.assertRaisesRegex(RuntimeError, "cannot classify all episodes"):
            fetch_rank_data.fetch_manbo_paid_set_ids(
                "600", request_json=Mock(return_value={"code": 200, "data": body})
            )

    def test_manbo_daily_publishes_unknown_paid_count_to_latest_and_same_day_trend(self):
        date = self.captured_at[:10]
        for sets, expected in (
            ([{"setId": "101"}], None),
            ([None], None),
            ([{"setId": "101", "payType": "unknown"}], None),
            ([{"setId": "101", "payType": 1}, {"setId": "102"}], None),
            ([], 0),
            ([{"setId": "101", "setPayType": "0"}], 0),
        ):
            with self.subTest(sets=sets):
                entry = {"view_count": 100, "PaidEpisodesCount": 5}
                store = {"manbo": {"ranks": {}, "dramas": {"600": entry}}}
                fake = FakeUpstash()
                upstash_v2.publish_normal_trend_v2("manbo", {
                    "dates": [date],
                    "dramas": {"600": {"samples": {date: {"metrics": entry.copy(), "ranks": []}}}},
                }, upstash=fake)
                body = {"title": "作品", "category": 1, "watchCount": 200, "setRespList": sets}
                with (
                    patch.object(fetch_rank_data, "request_manbo_json", return_value={"data": body}),
                    patch.object(fetch_rank_data, "upstash_request", fake),
                    patch.object(fetch_rank_data, "now_iso", return_value=self.captured_at),
                ):
                    fetch_rank_data._fetch_one_manbo("600", entry)
                    fetch_rank_data.upload_full_ranks(store)
                snapshots = fetch_rank_data.build_rank_snapshot_payloads(
                    store, platforms=("manbo",), history_date=date, generated_at=self.captured_at,
                )["manbo"]
                trend = fetch_rank_data.build_rank_trend_payload(
                    None, "manbo", date, snapshots["metrics"], snapshots["list"],
                    generated_at=self.captured_at,
                )
                upstash_v2.publish_normal_trend_v2("manbo", trend, upstash=fake)

                latest = json.loads(fake.strings["ranks:latest"])["manbo"]["dramas"]["600"]
                sample = json.loads(fake.hashes["ranks:trend:manbo:v2"]["600"])["samples"][date]["metrics"]
                for published in (latest, sample):
                    self.assertEqual(published["view_count"], 200)
                    self.assertEqual(published["PaidEpisodesCount"], expected)

    def test_manbo_invalid_payment_data_does_not_return_an_empty_paid_id_list(self):
        for sets in ([None], [{"setId": "101"}]):
            with self.subTest(sets=sets):
                requester = Mock(return_value={"code": 200, "data": {"setRespList": sets}})
                with self.assertRaisesRegex(RuntimeError, "cannot classify all episodes"):
                    fetch_rank_data.fetch_manbo_paid_set_ids("600", request_json=requester)
                self.assertEqual(requester.call_count, 2)

    def test_manbo_detail_counts_unique_paid_and_member_sets_only_when_list_exists(self):
        for sets, expected in ((None, None), ([], 0), ([
            {"setId": "free", "payType": 0},
            {"setId": "paid", "payType": 1},
            {"setId": "member", "vipFree": 1},
            {"setId": "paid", "payType": 1},
        ], 2)):
            with self.subTest(sets=sets):
                body = {"title": "drama", "category": 1, "setRespList": sets}
                entry = {}
                with patch.object(fetch_rank_data, "request_manbo_json", return_value={"data": body}):
                    fetch_rank_data._fetch_one_manbo("600", entry)
                self.assertEqual(entry.get("PaidEpisodesCount"), expected)

    def test_manbo_danmaku_records_count_without_changing_return_tuple(self):
        for failed in (False, True):
            with self.subTest(failed=failed):
                entry = {}
                result = {"paid_set_count": 5, "unique_user_count": 0,
                          "failed_pages": [{"error": "timeout"}] if failed else []}
                with (
                    patch.object(fetch_rank_data, "fetch_manbo_paid_danmaku_benchmark", return_value=result),
                    patch("builtins.print"),
                ):
                    if failed:
                        with self.assertRaises(RuntimeError):
                            fetch_rank_data.fetch_one_manbo_danmaku_count("600", entry=entry)
                    else:
                        self.assertEqual(fetch_rank_data.fetch_one_manbo_danmaku_count("600", entry=entry), ("600", 0))
                self.assertEqual(entry["PaidEpisodesCount"], 5)

    def test_manbo_missing_fallback_set_list_preserves_count_and_capture_marker(self):
        old_marker = "2026-11-16T00:10:00+00:00"
        for invalid_payload in ({}, {"setRespList": None}, {"setRespList": {}}):
            for existing in (False, True):
                with self.subTest(payload=invalid_payload, existing=existing):
                    entry = {"view_count": 100, "_metric_fetched_at": {"view_count": old_marker}}
                    if existing:
                        entry["PaidEpisodesCount"] = 5
                        entry["_metric_fetched_at"]["PaidEpisodesCount"] = old_marker
                    original = copy.deepcopy(entry)
                    progress = {}

                    def requester(url):
                        if "/web_manbo/dramaDetail" in url:
                            raise requests.exceptions.ReadTimeout("Web detail unavailable")
                        self.assertIn("/api/v530/radio/drama/detail", url)
                        return {"data": invalid_payload}

                    with (
                        patch.object(fetch_rank_data, "now_iso", return_value=self.captured_at),
                        patch("builtins.print"),
                    ):
                        with self.assertRaisesRegex(RuntimeError, "supported set list"):
                            fetch_rank_data.fetch_one_manbo_danmaku_count(
                                "600", request_json=requester, progress=progress, entry=entry,
                            )
                    self.assertEqual(entry, original)
                    self.assertEqual(progress, {})
                    store = {"manbo": {"dramas": {"600": entry}}}
                    metrics = fetch_rank_data._build_metric_payload(
                        store, "manbo", "2026-11-17", self.captured_at,
                    )
                    self.assertIsNone(metrics["dramas"]["600"]["PaidEpisodesCount"])

    def test_manbo_valid_empty_or_free_fallback_set_list_records_fresh_zero(self):
        for sets in ([], [{"setId": "free", "payType": 0}]):
            with self.subTest(sets=sets):
                entry = {"PaidEpisodesCount": 5}

                def requester(url):
                    if "/web_manbo/dramaDetail" in url:
                        raise requests.exceptions.ReadTimeout("Web detail unavailable")
                    self.assertIn("/api/v530/radio/drama/detail", url)
                    return {"data": {"setRespList": sets}}

                with (
                    patch.object(fetch_rank_data, "now_iso", return_value=self.captured_at),
                    patch("builtins.print"),
                ):
                    result = fetch_rank_data.fetch_one_manbo_danmaku_count(
                        "600", request_json=requester, entry=entry,
                    )
                self.assertEqual(result, ("600", 0))
                self.assertEqual(entry["PaidEpisodesCount"], 0)
                self.assertEqual(entry["_metric_fetched_at"]["PaidEpisodesCount"], self.captured_at)

    def test_daily_snapshot_and_v2_publish_add_count_preserving_old_metrics_and_history(self):
        for platform, third in (("missevan", "subscription_num"), ("manbo", "pay_count")):
            for count in (0, 5):
                with self.subTest(platform=platform, count=count):
                    original_metrics = {"view_count": 100, "danmaku_uid_count": 0, third: 20}
                    entry = {"name": "drama", **original_metrics, "PaidEpisodesCount": count}
                    entry["_metric_fetched_at"] = {key: self.captured_at for key in (*original_metrics, "PaidEpisodesCount")}
                    store = {platform: {"ranks": {}, "dramas": {"600": entry}}}
                    snapshots = fetch_rank_data.build_rank_snapshot_payloads(
                        store, platforms=(platform,), history_date="2026-11-17", generated_at=self.captured_at,
                    )
                    old = {"dates": ["2026-11-16"], "dramas": {"600": {"id": "600", "samples": {
                        "2026-11-16": {"generated_at": "old", "metrics": original_metrics, "ranks": []},
                    }}}}
                    snapshot = snapshots[platform]
                    trend = fetch_rank_data.build_rank_trend_payload(
                        old, platform, "2026-11-17", snapshot["metrics"], snapshot["list"],
                        generated_at=self.captured_at,
                    )
                    fake = FakeUpstash()
                    upstash_v2.publish_normal_trend_v2(platform, trend, upstash=fake)
                    saved = json.loads(fake.hashes[f"ranks:trend:{platform}:v2"]["600"])
                    samples = saved["samples"]
                    self.assertEqual(samples["2026-11-16"]["metrics"], original_metrics)
                    self.assertEqual(samples["2026-11-17"]["metrics"], {**original_metrics, "PaidEpisodesCount": count})
                    self.assertEqual(saved["version"], 2)

    def test_cached_count_without_successful_fetch_is_null_in_todays_snapshot(self):
        entry = {"PaidEpisodesCount": 5, "_metric_fetched_at": {"PaidEpisodesCount": "2026-11-16T00:10:00+00:00"}}
        store = {"missevan": {"dramas": {"97187": entry}}}
        metrics = fetch_rank_data._build_metric_payload(store, "missevan", "2026-11-17", self.captured_at)
        self.assertIsNone(metrics["dramas"]["97187"]["PaidEpisodesCount"])
        self.assertEqual(entry["PaidEpisodesCount"], 5)


if __name__ == "__main__":
    unittest.main()
