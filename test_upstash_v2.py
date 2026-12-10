from __future__ import annotations

import hashlib
import json
import unittest
from pathlib import Path

import upstash_v2
from manbo_cv_review import MANBO_CV_REVIEW_KEY, MANBO_INFO_WITH_CV_REVIEW_SCRIPT


class FakeUpstash:
    def __init__(self) -> None:
        self.strings: dict[str, str] = {}
        self.hashes: dict[str, dict[str, str]] = {}
        self.sets: dict[str, set[str]] = {}
        self.ttls: dict[str, int] = {}
        self.commands: list[list[object]] = []

    def __call__(self, command: list[object]) -> object:
        self.commands.append(command)
        operation = str(command[0]).upper()
        if operation == "GET":
            return self.strings.get(str(command[1]))
        if operation == "SET":
            self.strings[str(command[1])] = str(command[2])
            return "OK"
        if operation == "EXISTS":
            key = str(command[1])
            return int(key in self.strings or key in self.hashes)
        if operation == "HGETALL":
            result: list[str] = []
            for field, value in self.hashes.get(str(command[1]), {}).items():
                result.extend([field, value])
            return result
        if operation == "EVAL":
            if command[1] == MANBO_INFO_WITH_CV_REVIEW_SCRIPT:
                info_key, meta_key, queue_key = map(str, command[3:6])
                expected, encoded, meta, decisions = map(str, command[6:10])
                current = self.strings.get(info_key)
                token = hashlib.sha1(current.encode("utf-8")).hexdigest() if current is not None else "__missing__"
                if token != expected:
                    return 0
                if queue_key in self.strings or queue_key in self.hashes:
                    raise RuntimeError("CV review queue must be a Redis Set")
                self.strings[info_key] = encoded
                self.strings[meta_key] = meta
                for drama_id, required in json.loads(decisions).items():
                    if required:
                        self.sets.setdefault(queue_key, set()).add(drama_id)
                    else:
                        self.sets.get(queue_key, set()).discard(drama_id)
                return 1
            if command[1] == upstash_v2.REPAIR_RANK_ACTIVATE_SCRIPT:
                source, target, rank_key, latest_key = map(str, command[3:7])
                expected_trend, expected_rank, new_rank, expected_latest, new_latest = map(str, command[7:12])
                current_trend = self.hashes.get(target, {}).get("__meta__")
                if expected_trend == "__missing__":
                    if target in self.hashes:
                        return 0
                elif current_trend != expected_trend:
                    return 0
                if upstash_v2.string_cas_token(self.strings.get(rank_key)) != expected_rank:
                    return 0
                if upstash_v2.string_cas_token(self.strings.get(latest_key)) != expected_latest:
                    return 0
                self.hashes[target] = self.hashes.pop(source)
                self.ttls.pop(source, None)
                self.ttls.pop(target, None)
                self.strings[rank_key] = new_rank
                self.strings[latest_key] = new_latest
                return 1
            if command[1] == upstash_v2.JSON_WITH_META_PUBLISH_SCRIPT:
                data_key = str(command[3])
                meta_key = str(command[4])
                expected = str(command[5])
                current = self.strings.get(data_key)
                if expected == "__missing__":
                    if current is not None:
                        return 0
                elif current is None or hashlib.sha1(current.encode("utf-8")).hexdigest() != expected:
                    return 0
                self.strings[data_key] = str(command[6])
                self.strings[meta_key] = str(command[7])
                return 1
            if command[1] == upstash_v2.HASH_ACTIVATE_WITH_META_SCRIPT:
                source, target = str(command[3]), str(command[4])
                expected_meta = str(command[6])
                expected_rank_meta = str(command[7])
                current_meta = self.hashes.get(target, {}).get("__meta__")
                if expected_meta == "__missing__":
                    if target in self.hashes:
                        return 0
                elif current_meta != expected_meta:
                    return 0
                current_rank_meta = self.strings.get(str(command[5]))
                if expected_rank_meta == "__missing__":
                    if current_rank_meta is not None:
                        return 0
                elif current_rank_meta is None or hashlib.sha1(current_rank_meta.encode("utf-8")).hexdigest() != expected_rank_meta:
                    return 0
                self.hashes[target] = self.hashes.pop(source)
                self.ttls.pop(source, None)
                self.ttls.pop(target, None)
                self.strings[str(command[5])] = str(command[8])
                return 1
            if command[1] == upstash_v2.INFO_SOURCE_COMPARE_AND_PUBLISH_SCRIPT:
                v2_key = str(command[3])
                meta_key = str(command[4])
                expected = str(command[5])
                current = self.strings.get(v2_key)
                if expected == "__missing__":
                    if current is not None:
                        return 0
                elif current is None or hashlib.sha1(current.encode("utf-8")).hexdigest() != expected:
                    return 0
                self.strings[v2_key] = str(command[6])
                self.strings[meta_key] = str(command[7])
                return 1
            if command[1] == upstash_v2.RANK_STRING_PUBLISH_SCRIPT:
                current_meta = self.strings.get(str(command[4]))
                expected_meta = str(command[7])
                if expected_meta == "__missing__":
                    if current_meta is not None:
                        return 0
                elif current_meta is None or hashlib.sha1(current_meta.encode("utf-8")).hexdigest() != expected_meta:
                    return 0
                self.strings[str(command[3])] = str(command[5])
                self.strings[str(command[4])] = str(command[6])
                return 1
            v2_key = str(command[3])
            meta_key = str(command[4])
            expected = str(command[5])
            current = self.strings.get(v2_key, "")
            if hashlib.sha1(current.encode("utf-8")).hexdigest() != expected:
                return 0
            self.strings[meta_key] = str(command[6])
            return 1
        if operation == "HSET":
            target = self.hashes.setdefault(str(command[1]), {})
            created = 0
            for index in range(2, len(command), 2):
                field = str(command[index])
                created += int(field not in target)
                target[field] = str(command[index + 1])
            return created
        if operation == "EXPIRE":
            self.ttls[str(command[1])] = int(command[2])
            return 1
        if operation == "HLEN":
            return len(self.hashes.get(str(command[1]), {}))
        if operation == "HMGET":
            target = self.hashes.get(str(command[1]), {})
            return [target.get(str(field)) for field in command[2:]]
        raise AssertionError(command)


class UpstashV2Tests(unittest.TestCase):
    def test_cvid_map_and_meta_are_published_atomically(self) -> None:
        fake = FakeUpstash()
        payload = {
            "CV A": {"displayName": "CV A"},
            "CV B": {"displayName": "CV B"},
        }

        meta = upstash_v2.publish_cvid_map(payload, upstash=fake)

        encoded = fake.strings[upstash_v2.CVID_MAP_KEY]
        self.assertEqual(json.loads(encoded), payload)
        self.assertEqual(json.loads(fake.strings[upstash_v2.CVID_MAP_META_KEY]), meta)
        self.assertEqual(meta["schemaVersion"], 1)
        self.assertEqual(meta["dataKey"], upstash_v2.CVID_MAP_KEY)
        self.assertEqual(meta["recordCount"], 2)
        self.assertEqual(meta["contentSha1"], hashlib.sha1(encoded.encode("utf-8")).hexdigest())

    def test_cvid_map_publish_refuses_a_newer_remote_body_after_a_race(self) -> None:
        fake = FakeUpstash()
        original = upstash_v2.compact_json({"CV A": {"displayName": "CV A"}})
        newer = upstash_v2.compact_json({"CV B": {"displayName": "CV B"}})
        fake.strings[upstash_v2.CVID_MAP_KEY] = newer

        with self.assertRaisesRegex(RuntimeError, "concurrently changed"):
            upstash_v2.publish_cvid_map(
                {"CV A": {"displayName": "CV A", "avatar": "new"}},
                upstash=fake,
                source_encoded=original,
            )

        self.assertEqual(fake.strings[upstash_v2.CVID_MAP_KEY], newer)
        self.assertNotIn(upstash_v2.CVID_MAP_META_KEY, fake.strings)

    def test_backfill_cvid_map_meta_preserves_current_body(self) -> None:
        fake = FakeUpstash()
        encoded = json.dumps({"CV A": {"displayName": "CV A"}}, ensure_ascii=False, indent=2)
        fake.strings[upstash_v2.CVID_MAP_KEY] = encoded

        meta = upstash_v2.backfill_cvid_map_meta(upstash=fake)

        self.assertEqual(fake.strings[upstash_v2.CVID_MAP_KEY], encoded)
        self.assertEqual(json.loads(fake.strings[upstash_v2.CVID_MAP_META_KEY]), meta)
        self.assertEqual(meta["contentSha1"], hashlib.sha1(encoded.encode("utf-8")).hexdigest())

    def test_rank_string_publish_retries_meta_race_without_losing_other_resource(self) -> None:
        class RacingMetaUpstash(FakeUpstash):
            def __init__(self) -> None:
                super().__init__()
                self.raced = False

            def __call__(self, command: list[object]) -> object:
                if command[:2] == ["EVAL", upstash_v2.RANK_STRING_PUBLISH_SCRIPT] and not self.raced:
                    self.raced = True
                    self.strings[upstash_v2.RANK_META_KEY] = upstash_v2.compact_json(
                        {
                            "normal": {
                                "resources": {
                                    "ranks:latest": {
                                        "dataType": "string",
                                        "contentSha1": "other",
                                        "bytes": 10,
                                        "updatedAt": "other",
                                    }
                                }
                            }
                        }
                    )
                return super().__call__(command)

        fake = RacingMetaUpstash()
        upstash_v2.publish_rank_string(
            "ranks:cv:latest",
            {"generated_at": "2026-07-22T00:00:00+00:00"},
            scope="cv",
            upstash=fake,
        )

        meta = json.loads(fake.strings[upstash_v2.RANK_META_KEY])
        self.assertIn("ranks:latest", meta["normal"]["resources"])
        self.assertIn("ranks:cv:latest", meta["cv"]["resources"])

    def test_rank_string_publish_can_override_resource_time_without_changing_sample_time(self) -> None:
        fake = FakeUpstash()
        payload = {"date": "2026-11-06", "generated_at": "2026-11-06T05:17:38+00:00"}
        upstash_v2.publish_rank_string(
            "ranks:cv:latest", payload, scope="cv", upstash=fake,
            updated_at="2026-11-13T01:30:00+00:00",
        )
        meta = json.loads(fake.strings[upstash_v2.RANK_META_KEY])
        self.assertEqual(meta["cv"]["resources"]["ranks:cv:latest"]["updatedAt"], "2026-11-13T01:30:00+00:00")
        self.assertEqual(json.loads(fake.strings["ranks:cv:latest"]), payload)

    def test_cv_resource_time_uses_latest_subranking_and_legacy_payload_still_uses_sample_time(self) -> None:
        import build_cv_ranks

        sample_time = "2026-11-06T05:17:38+00:00"
        cases = [
            ({}, sample_time),
            ({"missevan": {"generated_at": "2026-11-13T01:30:00+00:00"},
              "manbo": {"generated_at": "2026-11-13T01:00:00+00:00"}}, "2026-11-13T01:30:00+00:00"),
            ({"missevan": {"generated_at": "2026-11-05T01:30:00+00:00"}}, sample_time),
            ({"missevan": {"generated_at": "2026-11-06T06:00:00+02:00"}}, sample_time),
        ]
        for series_meta, expected in cases:
            with self.subTest(meta=series_meta):
                fake = FakeUpstash()
                payload = {"date": "2026-11-06", "generated_at": sample_time}
                if series_meta:
                    payload["seriesCountMeta"] = series_meta
                build_cv_ranks.upload_cv_ranks(payload, upstash=fake)
                meta = json.loads(fake.strings[upstash_v2.RANK_META_KEY])
                self.assertEqual(meta["cv"]["resources"]["ranks:cv:latest"]["updatedAt"], expected)
                self.assertEqual(json.loads(fake.strings["ranks:cv:latest"]), payload)

    def test_watchcount_growth_rank_uses_independent_meta_scope(self) -> None:
        fake = FakeUpstash()
        fake.strings[upstash_v2.RANK_META_KEY] = upstash_v2.compact_json(
            {
                "normal": {"resources": {}},
                "cv": {
                    "updatedAt": "2026-08-28T12:00:00+00:00",
                    "publishedAt": "2026-08-28T12:00:00+00:00",
                    "resources": {
                        "ranks:weekly-growth:latest": {
                            "dataType": "string",
                            "contentSha1": "legacy-growth",
                            "bytes": 100,
                            "updatedAt": "2026-08-28T12:00:00+00:00",
                        },
                        "ranks:cv:latest": {
                            "dataType": "string",
                            "contentSha1": "cv-rank",
                            "bytes": 200,
                            "updatedAt": "2026-08-28T12:00:00+00:00",
                        },
                    },
                },
            }
        )

        upstash_v2.publish_rank_string(
            "ranks:weekly-growth:latest",
            {"generated_at": "2026-09-03T12:00:00+00:00"},
            scope="watchcountGrowth",
            upstash=fake,
        )

        meta = json.loads(fake.strings[upstash_v2.RANK_META_KEY])
        self.assertIn("ranks:weekly-growth:latest", meta["watchcountGrowth"]["resources"])
        self.assertNotIn("ranks:weekly-growth:latest", meta["cv"]["resources"])
        self.assertIn("ranks:cv:latest", meta["cv"]["resources"])

    def test_legacy_publish_mode_cannot_disable_v2_writes(self) -> None:
        fake = FakeUpstash()
        result = upstash_v2.publish_info_v2(
            "missevan:info:v2",
            {"100": {"title": "测试剧"}},
            upstash=fake,
        )

        self.assertIsNotNone(result)
        self.assertTrue(any(command[0] == "EVAL" for command in fake.commands))

    def test_every_info_writer_imports_the_shared_v2_publisher(self) -> None:
        root = Path(__file__).resolve().parent
        for filename in (
            "sync_new_drama_ids.py",
            "refresh_watch_counts.py",
            "backfill_missevan_covers.py",
            "backfill_manbo_covers.py",
        ):
            source = (root / filename).read_text(encoding="utf-8")
            self.assertIn("publish_info_v2(", source, filename)

    def test_info_v2_and_meta_are_published_from_the_same_payload(self) -> None:
        fake = FakeUpstash()
        payload = {"100": {"dramaId": 100, "title": "测试剧"}}
        meta = upstash_v2.publish_info_v2("missevan:info:v2", payload, upstash=fake, force=True)

        encoded = fake.strings["missevan:info:v2"]
        self.assertEqual(json.loads(encoded), payload)
        self.assertEqual(json.loads(fake.strings["missevan:info:meta:v2"]), meta)
        self.assertEqual(meta["contentSha1"], hashlib.sha1(encoded.encode("utf-8")).hexdigest())

    def test_info_publish_refuses_a_newer_remote_body_after_a_race(self) -> None:
        class RacingUpstash(FakeUpstash):
            def __init__(self) -> None:
                super().__init__()
                self.raced = False

            def __call__(self, command: list[object]) -> object:
                if str(command[0]).upper() == "EVAL" and not self.raced:
                    self.raced = True
                    self.strings["missevan:info:v2"] = upstash_v2.compact_json({"new": {"title": "更新内容"}})
                return super().__call__(command)

        fake = RacingUpstash()
        with self.assertRaisesRegex(RuntimeError, "concurrently changed"):
            upstash_v2.publish_info_v2(
                "missevan:info:v2",
                {"old": {"title": "旧内容"}},
                upstash=fake,
                force=True,
            )
        self.assertEqual(json.loads(fake.strings["missevan:info:v2"]), {"new": {"title": "更新内容"}})
        self.assertNotIn("missevan:info:meta:v2", fake.strings)

    def test_info_publish_never_updates_existing_v1(self) -> None:
        fake = FakeUpstash()
        old_source = json.dumps({"old": {"title": "旧内容"}}, ensure_ascii=False)
        fake.strings["missevan:info:v2"] = old_source
        fake.strings["missevan:info:v1"] = "legacy"
        upstash_v2.publish_info_v2(
            "missevan:info:v2",
            {"new": {"title": "更新内容"}},
            upstash=fake,
            force=True,
            source_encoded=old_source,
        )
        self.assertEqual(fake.strings["missevan:info:v1"], "legacy")
        eval_command = next(command for command in fake.commands if command[0] == "EVAL")
        self.assertEqual(eval_command[2], 2)
        self.assertNotIn("missevan:info:v1", eval_command)

    def test_normal_v2_retains_hot_dates_and_last_rank_summary(self) -> None:
        payload = {
            "version": 1,
            "platform": "missevan",
            "updated_at": "now",
            "dates": ["2026-01-01", "2026-02-01", "2026-03-01"],
            "dramas": {
                "100": {
                    "id": "100",
                    "name": "测试剧",
                    "samples": {
                        "2026-01-01": {
                            "generated_at": "old",
                            "metrics": {"view_count": 1, "reward_num": 9},
                            "ranks": [{"key": "hot", "name": "热榜", "position": 3}],
                        },
                        "2026-03-01": {
                            "generated_at": "new",
                            "metrics": {"view_count": 2, "subscription_num": 4, "reward_num": 10},
                            "ranks": [],
                        },
                    },
                }
            },
        }

        meta, fields = upstash_v2.build_normal_trend_v2(payload, "missevan", retention_dates=1)

        self.assertEqual(meta["dates"], ["2026-03-01"])
        self.assertEqual(fields["100"]["lastRank"]["date"], "2026-01-01")
        metrics = fields["100"]["samples"]["2026-03-01"]["metrics"]
        self.assertEqual(metrics, {"view_count": 2, "subscription_num": 4})

    def test_normal_v2_same_day_nulls_keep_previously_successful_metrics(self) -> None:
        current_meta = {
            "version": 2,
            "platform": "missevan",
            "dates": ["2026-09-29"],
            "retentionDates": 45,
        }
        current_fields = {
            "100": {
                "version": 2,
                "id": "100",
                "samples": {
                    "2026-09-29": {
                        "generated_at": "2026-09-29T02:00:00+00:00",
                        "metrics": {"view_count": 500, "danmaku_uid_count": 12, "PaidEpisodesCount": 5},
                        "ranks": [{"key": "hot", "name": "热榜", "position": 2}],
                    }
                },
            }
        }
        candidate_meta = {
            "version": 2,
            "platform": "missevan",
            "dates": ["2026-09-29"],
            "retentionDates": 45,
        }
        candidate_fields = {
            "100": {
                "version": 2,
                "id": "100",
                "samples": {
                    "2026-09-29": {
                        "generated_at": "2026-09-29T05:00:00+00:00",
                        "metrics": {"view_count": None, "danmaku_uid_count": None, "subscription_num": 7, "PaidEpisodesCount": None},
                        "ranks": None,
                    }
                },
            }
        }

        _meta, fields = upstash_v2.merge_normal_v2_authoritative(
            current_meta,
            current_fields,
            candidate_meta,
            candidate_fields,
        )
        sample = fields["100"]["samples"]["2026-09-29"]
        self.assertEqual(sample["metrics"], {"view_count": 500, "danmaku_uid_count": 12, "subscription_num": 7, "PaidEpisodesCount": 5})
        self.assertEqual(sample["ranks"], [{"key": "hot", "name": "热榜", "position": 2}])

    def test_same_day_explicitly_unavailable_danmaku_clears_old_count_until_recovered(self) -> None:
        previous_date, date = "2026-09-28", "2026-09-29"
        current_meta = {"dates": [previous_date, date], "retentionDates": 45}
        current_fields = {"100": {"samples": {
            previous_date: {"metrics": {"view_count": 80, "danmaku_uid_count": 15}},
            date: {"metrics": {"view_count": 100, "danmaku_uid_count": 20}},
        }}}
        candidate_meta, candidate_fields = upstash_v2.build_normal_trend_v2({
            "dates": [date],
            "dramas": {"100": {"samples": {date: {
                "metrics": {"view_count": 150, "danmaku_uid_count": None},
                "danmaku_uid_unavailable": True,
            }}}},
        }, "missevan")
        _, fields = upstash_v2.merge_normal_v2_authoritative(
            current_meta, current_fields, candidate_meta, candidate_fields,
        )
        samples = fields["100"]["samples"]
        self.assertEqual(samples[date]["metrics"], {"view_count": 150, "danmaku_uid_count": None})
        self.assertTrue(samples[date]["danmaku_uid_unavailable"])
        self.assertEqual(samples[previous_date], current_fields["100"]["samples"][previous_date])

        recovered = {"100": {"samples": {date: {"metrics": {"danmaku_uid_count": 0}}}}}
        _, fields = upstash_v2.merge_normal_v2_authoritative(current_meta, fields, candidate_meta, recovered)
        self.assertEqual(fields["100"]["samples"][date]["metrics"], {"view_count": 150, "danmaku_uid_count": 0})
        self.assertNotIn("danmaku_uid_unavailable", fields["100"]["samples"][date])

    def test_same_day_observed_empty_rank_list_clears_prior_rank(self) -> None:
        meta = {"version": 2, "platform": "missevan", "dates": ["2026-09-29"], "retentionDates": 45}
        current = {"100": {"samples": {"2026-09-29": {"metrics": {"view_count": 5}, "ranks": [{"key": "hot"}]}}}}
        incoming = {"100": {"samples": {"2026-09-29": {"metrics": {"view_count": 6}, "ranks": []}}}}

        _meta, fields = upstash_v2.merge_normal_v2_authoritative(meta, current, meta, incoming)

        self.assertEqual(fields["100"]["samples"]["2026-09-29"]["ranks"], [])

    def test_view_only_refresh_clears_todays_paid_episode_count(self) -> None:
        date = "2026-09-29"
        meta = {"version": 2, "platform": "missevan", "dates": [date], "retentionDates": 45}
        current = {"100": {"samples": {date: {
            "metrics": {"view_count": 5, "PaidEpisodesCount": 3, "danmaku_uid_count": 8},
        }}}}
        incoming = {"100": {"samples": {date: {
            "metrics": {"view_count": 6, "PaidEpisodesCount": None, "danmaku_uid_count": None},
        }}}}

        _meta, fields = upstash_v2.merge_normal_v2_authoritative(meta, current, meta, incoming)
        self.assertEqual(fields["100"]["samples"][date]["metrics"], {
            "view_count": 6, "PaidEpisodesCount": None, "danmaku_uid_count": 8,
        })

    def test_normal_v2_distinguishes_unobserved_ranks_from_observed_empty_ranks(self) -> None:
        payload = {
            "dates": ["2026-09-29"],
            "dramas": {
                "100": {"samples": {"2026-09-29": {"metrics": {"view_count": None}, "ranks": None}}},
                "101": {"samples": {"2026-09-29": {"metrics": {"view_count": None}, "ranks": []}}},
            },
        }

        _meta, fields = upstash_v2.build_normal_trend_v2(payload, "missevan")

        self.assertIsNone(fields["100"]["samples"]["2026-09-29"]["ranks"])
        self.assertEqual(fields["101"]["samples"]["2026-09-29"]["ranks"], [])

    def test_peak_v2_same_day_nulls_keep_previously_successful_sample(self) -> None:
        current_meta = {"version": 2, "kind": "peak", "dates": ["2026-09-29"], "retentionDates": 45}
        current_fields = {
            "系列剧": {
                "version": 2,
                "name": "系列剧",
                "samples": {
                    "2026-09-29": {
                        "view_count": 855745,
                        "position": 1,
                        "fetched_at": "2026-09-29T02:00:00+00:00",
                    }
                },
            }
        }
        candidate_meta = {"version": 2, "kind": "peak", "dates": ["2026-09-29"], "retentionDates": 45}
        candidate_fields = {
            "系列剧": {
                "version": 2,
                "name": "系列剧",
                "samples": {
                    "2026-09-29": {"view_count": None, "position": None, "fetched_at": None}
                },
            }
        }

        _meta, fields = upstash_v2.merge_normal_v2_authoritative(
            current_meta,
            current_fields,
            candidate_meta,
            candidate_fields,
        )

        self.assertEqual(
            fields["系列剧"]["samples"]["2026-09-29"],
            {
                "view_count": 855745,
                "position": 1,
                "fetched_at": "2026-09-29T02:00:00+00:00",
            },
        )

    def test_normal_v2_preserves_danmaku_not_required_marker(self) -> None:
        payload = {
            "dates": ["2026-07-16"],
            "dramas": {
                "100": {
                    "id": "100",
                    "name": "第31名",
                    "samples": {
                        "2026-07-16": {
                            "metrics": {"view_count": 10, "danmaku_uid_count": "无需抓取"},
                            "ranks": [{"key": "popular_weekly", "name": "人气周榜", "position": 31}],
                        }
                    },
                }
            },
        }

        _meta, fields = upstash_v2.build_normal_trend_v2(payload, "missevan")

        self.assertEqual(
            fields["100"]["samples"]["2026-07-16"]["metrics"]["danmaku_uid_count"],
            "无需抓取",
        )

    def test_atomic_hash_publish_replaces_stable_key_only_after_verification(self) -> None:
        fake = FakeUpstash()
        old_meta = '{"version":2,"revision":"old"}'
        fake.hashes["ranks:trend:missevan:v2"] = {"__meta__": old_meta, "old": "value"}

        upstash_v2.publish_hash_snapshot_atomic(
            "ranks:trend:missevan:v2",
            {"version": 2, "entityCount": 1},
            {"100": {"version": 2, "id": "100", "samples": {}}},
            upstash=fake,
            expected_meta_raw=old_meta,
        )

        stable = fake.hashes["ranks:trend:missevan:v2"]
        self.assertNotIn("old", stable)
        self.assertEqual(json.loads(stable["100"])["id"], "100")
        self.assertNotIn("ranks:trend:missevan:v2", fake.ttls)
        self.assertTrue(
            any(command[:2] == ["EVAL", upstash_v2.HASH_ACTIVATE_WITH_META_SCRIPT] for command in fake.commands)
        )

    def test_hash_publish_retries_rank_meta_race_without_losing_other_resource(self) -> None:
        class RacingMetaUpstash(FakeUpstash):
            def __init__(self) -> None:
                super().__init__()
                self.raced = False

            def __call__(self, command: list[object]) -> object:
                if command[:2] == ["EVAL", upstash_v2.HASH_ACTIVATE_WITH_META_SCRIPT] and not self.raced:
                    self.raced = True
                    self.strings[upstash_v2.RANK_META_KEY] = upstash_v2.compact_json(
                        {
                            "cv": {
                                "resources": {
                                    "ranks:cv:latest": {
                                        "dataType": "string",
                                        "contentSha1": "other",
                                        "bytes": 10,
                                        "updatedAt": "other",
                                    }
                                }
                            }
                        }
                    )
                return super().__call__(command)

        fake = RacingMetaUpstash()
        old_meta = '{"version":2,"revision":"old"}'
        key = "ranks:trend:missevan:v2"
        fake.hashes[key] = {"__meta__": old_meta, "old": "value"}

        upstash_v2.publish_hash_snapshot_atomic(
            key,
            {"version": 2, "updated_at": "2026-07-22T00:00:00+00:00"},
            {"100": {"version": 2, "id": "100", "samples": {}}},
            upstash=fake,
            expected_meta_raw=old_meta,
        )

        meta = json.loads(fake.strings[upstash_v2.RANK_META_KEY])
        self.assertIn("ranks:cv:latest", meta["cv"]["resources"])
        self.assertIn(key, meta["normal"]["resources"])

    def test_failed_hash_verification_keeps_the_stable_snapshot(self) -> None:
        class InvalidLengthUpstash(FakeUpstash):
            def __call__(self, command: list[object]) -> object:
                if str(command[0]).upper() == "HLEN" and ":staging:" in str(command[1]):
                    super().__call__(command)
                    return 0
                return super().__call__(command)

        fake = InvalidLengthUpstash()
        fake.hashes["ranks:trend:missevan:v2"] = {"old": "value"}

        with self.assertRaisesRegex(RuntimeError, "Hash verification failed"):
            upstash_v2.publish_hash_snapshot_atomic(
                "ranks:trend:missevan:v2",
                {"version": 2, "entityCount": 1},
                {"100": {"version": 2, "id": "100", "samples": {}}},
                upstash=fake,
                expected_meta_raw=None,
            )

        self.assertEqual(fake.hashes["ranks:trend:missevan:v2"], {"old": "value"})
        self.assertFalse(
            any(command[:2] == ["EVAL", upstash_v2.HASH_ACTIVATE_WITH_META_SCRIPT] for command in fake.commands)
        )

    def test_hash_publish_rejects_the_reserved_meta_field(self) -> None:
        fake = FakeUpstash()

        with self.assertRaisesRegex(ValueError, "Reserved hash field"):
            upstash_v2.publish_hash_snapshot_atomic(
                "ranks:trend:missevan:v2",
                {"version": 2},
                {"__meta__": {"id": "invalid"}},
                upstash=fake,
                expected_meta_raw=None,
            )

        self.assertEqual(fake.commands, [])


    def test_cv_merge_clears_stale_works_when_cv_is_absent_from_current_rankings(self) -> None:
        current_meta = {
            "platforms": {
                "missevan": {
                    "dates": ["2026-07-10"],
                    "updated_at": "2026-07-10T00:00:00+00:00",
                    "retentionDates": 50,
                },
                "manbo": {"dates": [], "retentionDates": 50},
            }
        }
        current_fields = {
            "missevan:旧CV": {
                "cvName": "旧CV",
                "works": [{"dramaId": "95512"}],
                "samples": {"2026-07-10": {"generated_at": "2026-07-10T00:00:00+00:00"}},
            }
        }
        candidate_meta = {
            "platforms": {
                "missevan": {
                    "dates": ["2026-07-17"],
                    "updated_at": "2026-07-17T00:00:00+00:00",
                    "retentionDates": 50,
                },
                "manbo": {"dates": [], "retentionDates": 50},
            }
        }
        candidate_fields = {
            "missevan:当前CV": {
                "cvName": "当前CV",
                "works": [{"dramaId": "100"}],
                "samples": {"2026-07-17": {"generated_at": "2026-07-17T00:00:00+00:00"}},
            }
        }

        _meta, fields = upstash_v2.merge_cv_trend_authoritative(
            current_meta,
            current_fields,
            candidate_meta,
            candidate_fields,
        )

        self.assertNotIn("works", fields["missevan:旧CV"])
        self.assertIn("2026-07-10", fields["missevan:旧CV"]["samples"])
        self.assertEqual(fields["missevan:当前CV"]["works"], [{"dramaId": "100"}])


    def test_cv_batch_meta_is_not_activated_when_staging_verification_fails(self) -> None:
        class InvalidLengthUpstash(FakeUpstash):
            def __call__(self, command: list[object]) -> object:
                if command[0] == "HLEN" and ":staging:" in str(command[1]):
                    return 0
                return super().__call__(command)

        fake = InvalidLengthUpstash()
        original = {"__meta__": upstash_v2.compact_json({"version": 3, "publicationId": "old"})}
        fake.hashes[upstash_v2.CV_TREND_V3_KEY] = original.copy()
        with self.assertRaisesRegex(RuntimeError, "Hash verification failed"):
            upstash_v2.publish_cv_trend_v3({}, {}, cvid_map={}, history_date="2026-07-17", generated_at="2026-07-17T00:00:00Z", publication_id="new", upstash=fake)
        self.assertEqual(fake.hashes[upstash_v2.CV_TREND_V3_KEY], original)
        self.assertNotIn(upstash_v2.RANK_META_KEY, fake.strings)

    def test_normal_publish_merges_latest_sample_into_authoritative_v2(self) -> None:
        fake = FakeUpstash()
        key = "ranks:trend:missevan:v2"
        fake.hashes[key] = {
            "__meta__": upstash_v2.compact_json(
                {
                    "version": 2,
                    "platform": "missevan",
                    "updated_at": "old",
                    "dates": ["2026-07-10"],
                    "retentionDates": 45,
                }
            ),
            "100": upstash_v2.compact_json(
                {
                    "version": 2,
                    "id": "100",
                    "name": "人工标题",
                    "samples": {"2026-07-10": {"metrics": {"view_count": 10}}},
                }
            ),
        }
        legacy_payload = {
            "version": 1,
            "platform": "missevan",
            "updated_at": "2026-07-17",
            "dates": ["2026-07-10", "2026-07-17"],
            "dramas": {
                "100": {
                    "id": "100",
                    "name": "抓取标题",
                    "samples": {
                        "2026-07-10": {"metrics": {"view_count": 999}, "ranks": []},
                        "2026-07-17": {"metrics": {"view_count": 20}, "ranks": []},
                    },
                }
            },
        }
        upstash_v2.publish_normal_trend_v2("missevan", legacy_payload, upstash=fake)
        saved = json.loads(fake.hashes[key]["100"])
        self.assertEqual(saved["samples"]["2026-07-10"]["metrics"]["view_count"], 10)
        self.assertEqual(saved["samples"]["2026-07-17"]["metrics"]["view_count"], 20)

    def test_runtime_publishers_do_not_reference_retired_upstash_keys(self) -> None:
        root = Path(__file__).resolve().parent
        sources = "\n".join(
            (root / filename).read_text(encoding="utf-8")
            for filename in (
                "upstash_v2.py",
                "sync_new_drama_ids.py",
                "fetch_rank_data.py",
                "build_cv_ranks.py",
                "archive_manager.py",
                "upstash_editor.py",
            )
        )
        for key in (
            "missevan:info:v1",
            "manbo:info:v1",
            "ranks:trend:missevan\"",
            "ranks:trend:manbo\"",
            "ranks:trend:cv:missevan",
            "ranks:trend:cv:manbo",
            "ranks:trend:peak:missevan\"",
            "watchcount:index",
            "watchcount:weekly:index",
        ):
            self.assertNotIn(key, sources)


if __name__ == "__main__":
    unittest.main()
