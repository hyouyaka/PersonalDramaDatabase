from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone
from typing import Callable

from cv_identity import CvIdentityIndex, confirmed_key, ensure_cv_identities, trend_key

from platform_sync import is_excluded_drama
from manbo_cv_review import (
    MANBO_CV_REVIEW_KEY, MANBO_INFO_WITH_CV_REVIEW_SCRIPT, manbo_cv_review_decisions,
)
from upstash_editor import (
    RANK_META_KEY,
    build_rank_meta_update,
    decode_hgetall,
    hash_content_stats,
)

INFO_V2_KEYS = {"missevan:info:v2", "manbo:info:v2"}
INFO_V2_META_KEYS = {
    "missevan:info:v2": "missevan:info:meta:v2",
    "manbo:info:v2": "manbo:info:meta:v2",
}
CVID_MAP_KEY = "cvid-map:v1"
CVID_MAP_META_KEY = "cvid-map:meta:v1"
NORMAL_TREND_V2_KEYS = {
    "missevan": "ranks:trend:missevan:v2",
    "manbo": "ranks:trend:manbo:v2",
}
PEAK_TREND_V2_KEY = "ranks:trend:peak:missevan:v2"
CV_TREND_V3_KEY = "ranks:trend:cv:v3"
NORMAL_TREND_V2_RETENTION_DATES = 45
CV_TREND_V3_RETENTION_DATES = 50
STAGING_TTL_SECONDS = 24 * 60 * 60
HASH_WRITE_CHUNK_SIZE = 100
_SOURCE_UNSET = object()

INFO_META_COMPARE_SCRIPT = """
local current = redis.call('GET', KEYS[1])
if not current or redis.sha1hex(current) ~= ARGV[1] then
  return 0
end
redis.call('SET', KEYS[2], ARGV[2])
return 1
"""

INFO_SOURCE_COMPARE_AND_PUBLISH_SCRIPT = """
local current = redis.call('GET', KEYS[1])
if ARGV[1] == '__missing__' then
  if current and current ~= false then
    return 0
  end
elseif not current or redis.sha1hex(current) ~= ARGV[1] then
  return 0
end
redis.call('SET', KEYS[1], ARGV[2])
redis.call('SET', KEYS[2], ARGV[3])
return 1
"""

JSON_WITH_META_PUBLISH_SCRIPT = """
local current = redis.call('GET', KEYS[1])
if ARGV[1] == '__missing__' then
  if current and current ~= false then
    return 0
  end
elseif not current or redis.sha1hex(current) ~= ARGV[1] then
  return 0
end
redis.call('SET', KEYS[1], ARGV[2])
redis.call('SET', KEYS[2], ARGV[3])
return 1
"""

HASH_ACTIVATE_SCRIPT = """
redis.call('RENAME', KEYS[1], KEYS[2])
redis.call('PERSIST', KEYS[2])
return 1
"""

HASH_ACTIVATE_WITH_META_SCRIPT = """
local current_meta = redis.call('HGET', KEYS[2], '__meta__')
if ARGV[1] == '__missing__' then
  if redis.call('EXISTS', KEYS[2]) == 1 then
    return 0
  end
elseif not current_meta or current_meta ~= ARGV[1] then
  return 0
end
local rank_meta = redis.call('GET', KEYS[3])
if ARGV[2] == '__missing__' then
  if rank_meta and rank_meta ~= false then
    return 0
  end
elseif not rank_meta or redis.sha1hex(rank_meta) ~= ARGV[2] then
  return 0
end
redis.call('RENAME', KEYS[1], KEYS[2])
redis.call('PERSIST', KEYS[2])
redis.call('SET', KEYS[3], ARGV[3])
return 1
"""

# Repair publication must commit latest, the selected trend and their resource
# metadata together, using the exact snapshots read before the merge.
REPAIR_RANK_ACTIVATE_SCRIPT = """
local current_meta = redis.call('HGET', KEYS[2], '__meta__')
if ARGV[1] == '__missing__' then
  if redis.call('EXISTS', KEYS[2]) == 1 then return 0 end
elseif not current_meta or current_meta ~= ARGV[1] then return 0 end
local rank_meta = redis.call('GET', KEYS[3])
if ARGV[2] == '__missing__' then
  if rank_meta and rank_meta ~= false then return 0 end
elseif not rank_meta or redis.sha1hex(rank_meta) ~= ARGV[2] then return 0 end
local latest = redis.call('GET', KEYS[4])
if not latest or redis.sha1hex(latest) ~= ARGV[4] then return 0 end
redis.call('RENAME', KEYS[1], KEYS[2])
redis.call('PERSIST', KEYS[2])
redis.call('SET', KEYS[3], ARGV[3])
redis.call('SET', KEYS[4], ARGV[5])
return 1
"""

RANK_STRING_PUBLISH_SCRIPT = """
local rank_meta = redis.call('GET', KEYS[2])
if ARGV[3] == '__missing__' then
  if rank_meta and rank_meta ~= false then
    return 0
  end
elseif not rank_meta or redis.sha1hex(rank_meta) ~= ARGV[3] then
  return 0
end
redis.call('SET', KEYS[1], ARGV[1])
redis.call('SET', KEYS[2], ARGV[2])
return 1
"""


def compact_json(payload: object) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def string_cas_token(raw: object) -> str:
    return hashlib.sha1(raw.encode("utf-8")).hexdigest() if isinstance(raw, str) else "__missing__"


def _verify_rank_resource(
    raw: object,
    *,
    scope: str,
    key: str,
    digest: str,
    byte_count: int,
    updated_at: str,
) -> None:
    if not isinstance(raw, (str, dict)):
        raise RuntimeError(f"Unable to verify {RANK_META_KEY} for {key}")
    meta = json.loads(raw) if isinstance(raw, str) else raw
    section = meta.get(scope) if isinstance(meta, dict) else None
    resources = section.get("resources") if isinstance(section, dict) else None
    resource = resources.get(key) if isinstance(resources, dict) else None
    if (
        not isinstance(resource, dict)
        or resource.get("contentSha1") != digest
        or int(resource.get("bytes") or -1) != byte_count
        or resource.get("updatedAt") != updated_at
    ):
        raise RuntimeError(f"Remote {RANK_META_KEY} verification failed for {key}")


def publish_rank_string(
    key: str,
    payload: object,
    *,
    scope: str,
    upstash: Callable[[list[object]], object],
    updated_at: str | None = None,
) -> dict:
    encoded = json.dumps(payload, ensure_ascii=False)
    digest = hashlib.sha1(encoded.encode("utf-8")).hexdigest()
    byte_count = len(encoded.encode("utf-8"))
    if updated_at is None:
        updated_at = datetime.now(timezone.utc).isoformat()
        if isinstance(payload, dict):
            if key == "ranks:latest":
                updated_at = str((payload.get("_meta") or {}).get("updated_at") or updated_at)
            elif payload.get("generated_at"):
                updated_at = str(payload.get("generated_at") or updated_at)
    rank_meta: dict | None = None
    for _attempt in range(3):
        current_meta = upstash(["GET", RANK_META_KEY])
        rank_meta = build_rank_meta_update(
            current_meta,
            scope=scope,
            key=key,
            data_type="string",
            content_sha1=digest,
            byte_count=byte_count,
            updated_at=updated_at,
        )
        result = upstash(
            [
                "EVAL",
                RANK_STRING_PUBLISH_SCRIPT,
                2,
                key,
                RANK_META_KEY,
                encoded,
                compact_json(rank_meta),
                string_cas_token(current_meta),
            ]
        )
        if int(result or 0) == 1:
            break
    else:
        raise RuntimeError(f"Concurrent updates prevented publishing {key} and {RANK_META_KEY}")
    assert rank_meta is not None
    if upstash(["GET", key]) != encoded:
        raise RuntimeError(f"Remote payload verification failed for {key}")
    _verify_rank_resource(
        upstash(["GET", RANK_META_KEY]),
        scope=scope,
        key=key,
        digest=digest,
        byte_count=byte_count,
        updated_at=updated_at,
    )
    return rank_meta


def info_v2_key(key: str) -> str:
    if key in INFO_V2_KEYS:
        return key
    raise ValueError(f"Unsupported info key: {key}")


def _record_count(key: str, payload: object) -> int:
    v2_key = info_v2_key(key)
    if v2_key == "missevan:info:v2" and isinstance(payload, dict):
        return len(payload)
    if v2_key == "manbo:info:v2" and isinstance(payload, dict):
        records = payload.get("records")
        return len(records) if isinstance(records, list) else 0
    return 0


def build_info_v2_meta(key: str, encoded: str, payload: object) -> dict:
    v2_key = info_v2_key(key)
    return {
        "schemaVersion": 2,
        "dataKey": v2_key,
        "contentSha1": hashlib.sha1(encoded.encode("utf-8")).hexdigest(),
        "updatedAt": datetime.now(timezone.utc).isoformat(),
        "recordCount": _record_count(v2_key, payload),
        "bytes": len(encoded.encode("utf-8")),
    }


def build_cvid_map_meta(encoded: str, payload: object) -> dict:
    return {
        "schemaVersion": 1,
        "dataKey": CVID_MAP_KEY,
        "contentSha1": hashlib.sha1(encoded.encode("utf-8")).hexdigest(),
        "updatedAt": datetime.now(timezone.utc).isoformat(),
        "recordCount": len(payload) if isinstance(payload, dict) else 0,
        "bytes": len(encoded.encode("utf-8")),
    }


def publish_cvid_map(
    payload: object,
    *,
    upstash: Callable[[list[object]], object],
    source_encoded: str | None | object = _SOURCE_UNSET,
) -> dict:
    if not isinstance(payload, dict):
        raise ValueError(f"{CVID_MAP_KEY} payload must be a JSON object")
    if source_encoded is _SOURCE_UNSET:
        source_encoded = upstash(["GET", CVID_MAP_KEY])
    previous = json.loads(source_encoded) if isinstance(source_encoded, str) else {}
    ensure_cv_identities(payload, previous)
    encoded = compact_json(payload)
    expected = string_cas_token(source_encoded)
    meta = build_cvid_map_meta(encoded, payload)
    result = upstash(
        [
            "EVAL",
            JSON_WITH_META_PUBLISH_SCRIPT,
            2,
            CVID_MAP_KEY,
            CVID_MAP_META_KEY,
            expected,
            encoded,
            compact_json(meta),
        ]
    )
    if int(result or 0) != 1:
        raise RuntimeError(f"Refusing to overwrite concurrently changed data: {CVID_MAP_KEY}")
    if upstash(["GET", CVID_MAP_KEY]) != encoded:
        raise RuntimeError(f"Remote payload verification failed for {CVID_MAP_KEY}")
    verified_meta_raw = upstash(["GET", CVID_MAP_META_KEY])
    verified_meta = json.loads(verified_meta_raw) if isinstance(verified_meta_raw, str) else verified_meta_raw
    if (
        not isinstance(verified_meta, dict)
        or verified_meta.get("dataKey") != CVID_MAP_KEY
        or verified_meta.get("contentSha1") != meta["contentSha1"]
        or int(verified_meta.get("recordCount", -1)) != meta["recordCount"]
        or int(verified_meta.get("bytes") or -1) != meta["bytes"]
        or verified_meta.get("updatedAt") != meta["updatedAt"]
    ):
        raise RuntimeError(f"Remote meta verification failed for {CVID_MAP_KEY}")
    print(f"[ok] published {CVID_MAP_KEY} and {CVID_MAP_META_KEY} ({meta['bytes']} bytes)")
    return meta


def backfill_cvid_map_meta(*, upstash: Callable[[list[object]], object]) -> dict:
    encoded = upstash(["GET", CVID_MAP_KEY])
    if not isinstance(encoded, str) or not encoded:
        raise RuntimeError(f"Unable to backfill {CVID_MAP_META_KEY}: {CVID_MAP_KEY} is empty")
    payload = json.loads(encoded)
    if not isinstance(payload, dict):
        raise RuntimeError(f"Unable to backfill {CVID_MAP_META_KEY}: {CVID_MAP_KEY} is not a JSON object")
    meta = build_cvid_map_meta(encoded, payload)
    result = upstash(
        [
            "EVAL",
            INFO_META_COMPARE_SCRIPT,
            2,
            CVID_MAP_KEY,
            CVID_MAP_META_KEY,
            string_cas_token(encoded),
            compact_json(meta),
        ]
    )
    if int(result or 0) != 1:
        raise RuntimeError(f"Refusing to backfill {CVID_MAP_META_KEY}: {CVID_MAP_KEY} changed concurrently")
    verified = upstash(["GET", CVID_MAP_META_KEY])
    verified_meta = json.loads(verified) if isinstance(verified, str) else verified
    if verified_meta != meta:
        raise RuntimeError(f"Remote meta verification failed for {CVID_MAP_META_KEY}")
    print(f"[ok] backfilled {CVID_MAP_META_KEY} from current {CVID_MAP_KEY}")
    return meta


def publish_info_v2(
    key: str,
    payload: object,
    *,
    upstash: Callable[[list[object]], object],
    force: bool = False,
    source_encoded: str | None = None,
) -> dict | None:
    v2_key = info_v2_key(key)
    normalized = json.loads(json.dumps(payload, ensure_ascii=False))
    if v2_key == "manbo:info:v2":
        if not isinstance(normalized, dict):
            raise ValueError("manbo:info:v2 payload must be a JSON object")
        normalized["updatedAt"] = datetime.now(timezone.utc).isoformat()
    encoded = compact_json(normalized)
    meta_key = INFO_V2_META_KEYS[v2_key]
    if source_encoded is None:
        current = upstash(["GET", v2_key])
        expected = (
            hashlib.sha1(current.encode("utf-8")).hexdigest()
            if isinstance(current, str)
            else "__missing__"
        )
    else:
        expected = hashlib.sha1(source_encoded.encode("utf-8")).hexdigest()
    meta = build_info_v2_meta(v2_key, encoded, normalized)
    decisions = manbo_cv_review_decisions(normalized) if v2_key == "manbo:info:v2" else {}
    if decisions:
        command = [
            "EVAL", MANBO_INFO_WITH_CV_REVIEW_SCRIPT, 3,
            v2_key, meta_key, MANBO_CV_REVIEW_KEY,
            expected, encoded, compact_json(meta), compact_json(decisions),
        ]
    else:
        command = [
            "EVAL",
            INFO_SOURCE_COMPARE_AND_PUBLISH_SCRIPT,
            2,
            v2_key,
            meta_key,
            expected,
            encoded,
            compact_json(meta),
        ]
    result = upstash(command)
    if int(result or 0) != 1:
        raise RuntimeError(f"Refusing to overwrite concurrently changed info v2: {v2_key}")
    if upstash(["GET", v2_key]) != encoded:
        raise RuntimeError(f"Remote payload verification failed for {v2_key}")
    verified_meta_raw = upstash(["GET", meta_key])
    verified_meta = json.loads(verified_meta_raw) if isinstance(verified_meta_raw, str) else verified_meta_raw
    if (
        not isinstance(verified_meta, dict)
        or verified_meta.get("contentSha1") != meta["contentSha1"]
        or int(verified_meta.get("bytes") or -1) != meta["bytes"]
        or verified_meta.get("updatedAt") != meta["updatedAt"]
    ):
        raise RuntimeError(f"Remote meta verification failed for {v2_key}")
    print(f"[ok] published authoritative {v2_key} and {meta_key} ({meta['bytes']} bytes)")
    return meta


def _normalized_rank(rank: object) -> dict | None:
    if not isinstance(rank, dict):
        return None
    key = str(rank.get("key") or "").strip()
    if not key:
        return None
    return {
        "key": key,
        "name": str(rank.get("name") or key).strip(),
        "position": rank.get("position"),
    }


def build_normal_trend_v2(payload: dict, platform: str, *, retention_dates: int = NORMAL_TREND_V2_RETENTION_DATES) -> tuple[dict, dict[str, dict]]:
    dates = sorted({str(value) for value in payload.get("dates") or [] if value})
    kept_dates = dates[-retention_dates:]
    kept = set(kept_dates)
    third_metric = "subscription_num" if platform == "missevan" else "pay_count"
    fields: dict[str, dict] = {}
    for raw_id, raw_entry in (payload.get("dramas") or {}).items():
        if not isinstance(raw_entry, dict):
            continue
        all_samples = raw_entry.get("samples") if isinstance(raw_entry.get("samples"), dict) else {}
        last_rank = None
        samples: dict[str, dict] = {}
        for date, raw_sample in sorted(all_samples.items()):
            if not isinstance(raw_sample, dict):
                continue
            ranks = [rank for rank in (_normalized_rank(item) for item in raw_sample.get("ranks") or []) if rank]
            if ranks and str(date) not in kept:
                last_rank = {"date": str(date), "ranks": ranks}
            if str(date) not in kept:
                continue
            raw_metrics = raw_sample.get("metrics") if isinstance(raw_sample.get("metrics"), dict) else {}
            metrics = {
                key: raw_metrics.get(key)
                for key in ("view_count", "danmaku_uid_count", third_metric, "PaidEpisodesCount")
                if key in raw_metrics
            }
            samples[str(date)] = {
                "generated_at": str(raw_sample.get("generated_at") or ""),
                "metrics": metrics,
                "ranks": ranks if raw_sample.get("ranks") is not None else None,
            }
            if raw_sample.get("danmaku_uid_unavailable") is True and metrics.get("danmaku_uid_count") is None:
                samples[str(date)]["danmaku_uid_unavailable"] = True
        if not samples:
            continue
        drama_id = str(raw_entry.get("id") or raw_id)
        record = {
            "version": 2,
            "id": drama_id,
            "name": str(raw_entry.get("name") or drama_id),
            "cover": raw_entry.get("cover", ""),
            "maincvs": raw_entry.get("maincvs") or [],
            "catalogName": raw_entry.get("catalogName", ""),
            "payStatus": raw_entry.get("payStatus", ""),
            "createTime": raw_entry.get("createTime", ""),
            "updated_at": raw_entry.get("updated_at", ""),
            "samples": samples,
        }
        if last_rank:
            record["lastRank"] = last_rank
        fields[drama_id] = record
    meta = {
        "version": 2,
        "platform": platform,
        "updated_at": str(payload.get("updated_at") or ""),
        "dates": kept_dates,
        "entityCount": len(fields),
        "retentionDates": retention_dates,
    }
    return meta, fields


def build_peak_trend_v2(payload: dict, *, retention_dates: int = NORMAL_TREND_V2_RETENTION_DATES) -> tuple[dict, dict[str, dict]]:
    dates = sorted({str(value) for value in payload.get("dates") or [] if value})
    kept_dates = dates[-retention_dates:]
    kept = set(kept_dates)
    fields: dict[str, dict] = {}
    for raw_name, raw_entry in (payload.get("series") or {}).items():
        if not isinstance(raw_entry, dict):
            continue
        samples = {}
        last_rank = None
        for date, sample in sorted((raw_entry.get("samples") or {}).items()):
            if not isinstance(sample, dict):
                continue
            if sample.get("position") is not None and str(date) not in kept:
                last_rank = {
                    "date": str(date),
                    "ranks": [{"key": "peak", "name": "巅峰榜", "position": sample.get("position")}],
                }
            if str(date) in kept:
                samples[str(date)] = sample
        if not samples:
            continue
        name = str(raw_entry.get("name") or raw_name)
        record = {**raw_entry, "version": 2, "name": name, "samples": samples}
        if last_rank:
            record["lastRank"] = last_rank
        fields[name] = record
    meta = {
        "version": 2,
        "platform": "missevan",
        "kind": "peak",
        "updated_at": str(payload.get("updated_at") or ""),
        "dates": kept_dates,
        "entityCount": len(fields),
        "retentionDates": retention_dates,
    }
    return meta, fields


def _load_hash_snapshot(
    key: str,
    *,
    upstash: Callable[[list[object]], object],
) -> tuple[dict, dict[str, dict], str | None]:
    raw = decode_hgetall(upstash(["HGETALL", key]))
    if not raw:
        return {}, {}, None
    raw_meta = raw.get("__meta__")
    if raw_meta is None:
        raise RuntimeError(f"Invalid authoritative trend Hash: {key} is missing __meta__")
    try:
        meta = json.loads(raw_meta)
        fields = {
            field: json.loads(value)
            for field, value in raw.items()
            if field != "__meta__"
        }
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Invalid authoritative trend Hash: {key}") from exc
    if not isinstance(meta, dict) or not all(isinstance(value, dict) for value in fields.values()):
        raise RuntimeError(f"Invalid authoritative trend Hash shape: {key}")
    return meta, fields, raw_meta


def _merge_latest_entity_samples(
    current_fields: dict[str, dict],
    candidate_fields: dict[str, dict],
    *,
    incoming_dates: set[str],
    kept_dates: set[str],
) -> dict[str, dict]:
    merged = json.loads(json.dumps(current_fields, ensure_ascii=False))
    for field, candidate in candidate_fields.items():
        existing = merged.get(field) if isinstance(merged.get(field), dict) else {}
        existing_samples = existing.get("samples") if isinstance(existing.get("samples"), dict) else {}
        candidate_samples = candidate.get("samples") if isinstance(candidate.get("samples"), dict) else {}
        samples = {
            str(date): sample
            for date, sample in existing_samples.items()
            if str(date) in kept_dates
        }
        for date, sample in candidate_samples.items():
            if str(date) in incoming_dates:
                date_key = str(date)
                previous = samples.get(date_key)
                if isinstance(previous, dict) and isinstance(sample, dict):
                    merged_sample = {**previous, **sample}
                    previous_metrics = previous.get("metrics") if isinstance(previous.get("metrics"), dict) else {}
                    incoming_metrics = sample.get("metrics") if isinstance(sample.get("metrics"), dict) else {}
                    if isinstance(previous.get("metrics"), dict) or isinstance(sample.get("metrics"), dict):
                        merged_metrics = {**previous_metrics, **incoming_metrics}
                        for metric, value in incoming_metrics.items():
                            if metric == "PaidEpisodesCount" and incoming_metrics.get("view_count") is not None:
                                continue
                            if metric == "danmaku_uid_count" and sample.get("danmaku_uid_unavailable") is True:
                                continue
                            if value is None and previous_metrics.get(metric) is not None:
                                merged_metrics[metric] = previous_metrics[metric]
                        merged_sample["metrics"] = merged_metrics
                        if merged_metrics.get("danmaku_uid_count") is not None:
                            merged_sample.pop("danmaku_uid_unavailable", None)
                    for metric in ("view_count", "position", "fetched_at"):
                        if sample.get(metric) is None and previous.get(metric) is not None:
                            merged_sample[metric] = previous[metric]
                    if sample.get("ranks") is None and previous.get("ranks") is not None:
                        merged_sample["ranks"] = previous["ranks"]
                    samples[date_key] = merged_sample
                else:
                    samples[date_key] = sample
        record = {**existing, **candidate, "samples": samples}
        if samples:
            merged[field] = record
    for field, record in list(merged.items()):
        samples = record.get("samples") if isinstance(record, dict) else None
        if not isinstance(samples, dict):
            merged.pop(field, None)
            continue
        record["samples"] = {
            str(date): sample for date, sample in samples.items() if str(date) in kept_dates
        }
        if not record["samples"]:
            merged.pop(field, None)
    return merged


def merge_normal_v2_authoritative(
    current_meta: dict,
    current_fields: dict[str, dict],
    candidate_meta: dict,
    candidate_fields: dict[str, dict],
) -> tuple[dict, dict[str, dict]]:
    retention = int(current_meta.get("retentionDates") or candidate_meta.get("retentionDates") or NORMAL_TREND_V2_RETENTION_DATES)
    candidate_dates = [str(value) for value in candidate_meta.get("dates") or [] if value]
    incoming_dates = {max(candidate_dates)} if candidate_dates else set()
    all_dates = sorted(
        {
            *(str(value) for value in current_meta.get("dates") or [] if value),
            *candidate_dates,
        }
    )
    kept_dates = set(all_dates[-retention:])
    fields = _merge_latest_entity_samples(
        current_fields,
        candidate_fields,
        incoming_dates=incoming_dates,
        kept_dates=kept_dates,
    )
    meta = {
        **current_meta,
        **candidate_meta,
        "dates": sorted(kept_dates),
        "entityCount": len(fields),
        "retentionDates": retention,
    }
    return meta, fields


def merge_cv_trend_authoritative(
    current_meta: dict,
    current_fields: dict[str, dict],
    candidate_meta: dict,
    candidate_fields: dict[str, dict],
) -> tuple[dict, dict[str, dict]]:
    fields = json.loads(json.dumps(current_fields, ensure_ascii=False))
    platforms_meta: dict[str, dict] = {}
    for platform in ("missevan", "manbo"):
        current_platform = ((current_meta.get("platforms") or {}).get(platform) or {})
        candidate_platform = ((candidate_meta.get("platforms") or {}).get(platform) or {})
        retention = int(
            current_platform.get("retentionDates")
            or candidate_platform.get("retentionDates")
            or CV_TREND_V3_RETENTION_DATES
        )
        candidate_dates = [str(value) for value in candidate_platform.get("dates") or [] if value]
        incoming_dates = {max(candidate_dates)} if candidate_dates else set()
        all_dates = sorted(
            {
                *(str(value) for value in current_platform.get("dates") or [] if value),
                *candidate_dates,
            }
        )
        kept_dates = set(all_dates[-retention:])
        prefix = f"{platform}:"
        platform_current = {field: item for field, item in fields.items() if field.startswith(prefix)}
        platform_candidate = {
            field: item for field, item in candidate_fields.items() if field.startswith(prefix)
        }
        platform_merged = _merge_latest_entity_samples(
            platform_current,
            platform_candidate,
            incoming_dates=incoming_dates,
            kept_dates=kept_dates,
        )
        for field, record in platform_merged.items():
            candidate = platform_candidate.get(field)
            if isinstance(candidate, dict) and "works" in candidate:
                record["works"] = json.loads(json.dumps(candidate["works"], ensure_ascii=False))
            else:
                record.pop("works", None)
        for field in [field for field in fields if field.startswith(prefix)]:
            fields.pop(field)
        fields.update(platform_merged)
        platforms_meta[platform] = {
            **current_platform,
            **candidate_platform,
            "dates": sorted(kept_dates),
            "entityCount": len(platform_merged),
            "retentionDates": retention,
        }
    meta = {
        **current_meta,
        **candidate_meta,
        "platforms": platforms_meta,
        "entityCount": len(fields),
    }
    return meta, fields


def _rank_scope_for_hash(key: str) -> str:
    return "cv" if key == CV_TREND_V3_KEY else "normal"


def decorate_hash_meta(meta: dict, fields: dict[str, dict]) -> tuple[dict, dict[str, str]]:
    encoded_fields = {
        str(field): compact_json(value)
        for field, value in sorted(fields.items())
    }
    digest, byte_count = hash_content_stats(encoded_fields)
    decorated = {
        **meta,
        "version": meta.get("version", 2),
        "updated_at": str(meta.get("updated_at") or datetime.now(timezone.utc).isoformat()),
        "revision": uuid.uuid4().hex,
        "contentSha1": digest,
        "entityCount": len(fields),
        "bytes": byte_count,
    }
    return decorated, encoded_fields


def publish_hash_snapshot_atomic(
    stable_key: str,
    meta: dict,
    fields: dict[str, dict],
    *,
    upstash: Callable[[list[object]], object],
    expected_meta_raw: str | None,
    chunk_size: int = HASH_WRITE_CHUNK_SIZE,
    latest_update: tuple[dict, str] | None = None,
) -> None:
    if any(str(field) == "__meta__" for field in fields):
        raise ValueError(f"Reserved hash field __meta__ cannot be published to {stable_key}")
    latest_encoded = None
    if latest_update is not None:
        if stable_key not in NORMAL_TREND_V2_KEYS.values() or not isinstance(latest_update[1], str):
            raise ValueError("Repair publication requires a normal trend and an existing latest snapshot")
        latest_encoded = json.dumps(latest_update[0], ensure_ascii=False)
        latest_digest = hashlib.sha1(latest_encoded.encode("utf-8")).hexdigest()
        latest_bytes = len(latest_encoded.encode("utf-8"))
        latest_updated_at = str(latest_update[0]["_meta"]["updated_at"])
    staging_key = f"{stable_key}:staging:{uuid.uuid4().hex}"
    meta, raw_fields = decorate_hash_meta(meta, fields)
    encoded_fields = [("__meta__", compact_json(meta)), *sorted(raw_fields.items())]
    effective_chunk_size = max(1, min(chunk_size, HASH_WRITE_CHUNK_SIZE))
    try:
        for offset in range(0, len(encoded_fields), effective_chunk_size):
            chunk = encoded_fields[offset : offset + effective_chunk_size]
            args: list[object] = ["HSET", staging_key]
            for field, value in chunk:
                args.extend([field, value])
            result = upstash(args)
            if not isinstance(result, int) or isinstance(result, bool) or result != len(chunk):
                raise RuntimeError(
                    f"Unexpected HSET result for {staging_key}: {result!r} != {len(chunk)}"
                )
            if offset == 0:
                expire_result = upstash(["EXPIRE", staging_key, STAGING_TTL_SECONDS])
                if int(expire_result or 0) != 1:
                    raise RuntimeError(f"Failed to set staging TTL for {staging_key}: {expire_result!r}")
        actual = int(upstash(["HLEN", staging_key]) or 0)
        if actual != len(encoded_fields):
            raise RuntimeError(f"Hash verification failed for {staging_key}: {actual} != {len(encoded_fields)}")
        sample_fields = ["__meta__"] + [field for field, _value in encoded_fields[1:2]]
        sample_values = upstash(["HMGET", staging_key, *sample_fields])
        if not isinstance(sample_values, list) or len(sample_values) != len(sample_fields):
            raise RuntimeError(f"Unable to sample {staging_key}")
        for value in sample_values:
            json.loads(value)
        digest = str(meta["contentSha1"])
        byte_count = int(meta["bytes"])
        rank_meta: dict | None = None
        for _attempt in range(3):
            current_rank_meta = upstash(["GET", RANK_META_KEY])
            rank_meta = build_rank_meta_update(
                current_rank_meta,
                scope=_rank_scope_for_hash(stable_key),
                key=stable_key,
                data_type="hash",
                content_sha1=digest,
                byte_count=byte_count,
                updated_at=str(meta.get("updated_at") or datetime.now(timezone.utc).isoformat()),
            )
            if latest_update is not None:
                rank_meta = build_rank_meta_update(
                    rank_meta, scope="normal", key="ranks:latest", data_type="string",
                    content_sha1=latest_digest, byte_count=latest_bytes, updated_at=latest_updated_at,
                )
                command = [
                    "EVAL", REPAIR_RANK_ACTIVATE_SCRIPT, 4,
                    staging_key, stable_key, RANK_META_KEY, "ranks:latest",
                    expected_meta_raw if expected_meta_raw is not None else "__missing__",
                    string_cas_token(current_rank_meta), compact_json(rank_meta),
                    string_cas_token(latest_update[1]), latest_encoded,
                ]
            else:
                command = [
                    "EVAL", HASH_ACTIVATE_WITH_META_SCRIPT, 3,
                    staging_key, stable_key, RANK_META_KEY,
                    expected_meta_raw if expected_meta_raw is not None else "__missing__",
                    string_cas_token(current_rank_meta), compact_json(rank_meta),
                ]
            result = upstash(command)
            if int(result or 0) == 1:
                break
        else:
            raise RuntimeError(f"Concurrent update detected while activating {stable_key}")
        assert rank_meta is not None
        verified = decode_hgetall(upstash(["HGETALL", stable_key]))
        verified_digest, verified_bytes = hash_content_stats(verified)
        verified_meta_raw = verified.get("__meta__")
        verified_meta = json.loads(verified_meta_raw) if isinstance(verified_meta_raw, str) else None
        if (
            verified_digest != digest
            or verified_bytes != byte_count
            or not isinstance(verified_meta, dict)
            or verified_meta.get("contentSha1") != digest
            or int(verified_meta.get("bytes") or -1) != byte_count
        ):
            raise RuntimeError(f"Remote Hash verification failed for {stable_key}")
        _verify_rank_resource(
            upstash(["GET", RANK_META_KEY]),
            scope=_rank_scope_for_hash(stable_key),
            key=stable_key,
            digest=digest,
            byte_count=byte_count,
            updated_at=str(meta.get("updated_at") or ""),
        )
        if latest_update is not None:
            if upstash(["GET", "ranks:latest"]) != latest_encoded:
                raise RuntimeError("Remote payload verification failed for ranks:latest")
            _verify_rank_resource(
                upstash(["GET", RANK_META_KEY]), scope="normal", key="ranks:latest",
                digest=latest_digest, byte_count=latest_bytes, updated_at=latest_updated_at,
            )
    except Exception:
        try:
            upstash(["EXPIRE", staging_key, STAGING_TTL_SECONDS])
        except Exception:
            pass
        raise
    print(f"[ok] published {stable_key} ({len(fields)} entities)")


def publish_repaired_rank_snapshot(
    platform: str,
    latest_payload: dict,
    trend_payload: dict,
    *,
    source_latest_raw: str,
    upstash: Callable[[list[object]], object],
) -> None:
    """Atomically publish a freshly merged repair, rejecting concurrent data changes."""
    meta = {
        **trend_payload.get("_source_meta", {}),
        "version": 2,
        "platform": platform,
        "updated_at": trend_payload["updated_at"],
        "dates": trend_payload["dates"],
    }
    publish_hash_snapshot_atomic(
        NORMAL_TREND_V2_KEYS[platform], meta, trend_payload["dramas"],
        upstash=upstash, expected_meta_raw=trend_payload["_source_meta_raw"],
        latest_update=(latest_payload, source_latest_raw),
    )


def publish_normal_trend_v2(platform: str, payload: dict, *, upstash: Callable[[list[object]], object], force: bool = False) -> None:
    key = NORMAL_TREND_V2_KEYS[platform]
    if force and int(upstash(["EXISTS", key]) or 0) == 1:
        raise RuntimeError(f"Refusing legacy backfill: authoritative v2 already exists: {key}")
    candidate_meta, candidate_fields = build_normal_trend_v2(payload, platform)
    current_meta, current_fields, current_meta_raw = _load_hash_snapshot(key, upstash=upstash)
    if current_fields:
        meta, fields = merge_normal_v2_authoritative(
            current_meta,
            current_fields,
            candidate_meta,
            candidate_fields,
        )
    else:
        meta, fields = candidate_meta, candidate_fields
    # Historical entities may have no candidate when no metric was captured.
    # Clear CV bindings after merging so retained history is covered as well.
    for drama_id, record in fields.items():
        if is_excluded_drama(platform, drama_id):
            record["maincvs"] = None
    publish_hash_snapshot_atomic(
        NORMAL_TREND_V2_KEYS[platform],
        meta,
        fields,
        upstash=upstash,
        expected_meta_raw=current_meta_raw,
    )


def publish_peak_trend_v2(payload: dict, *, upstash: Callable[[list[object]], object], force: bool = False) -> None:
    if force and int(upstash(["EXISTS", PEAK_TREND_V2_KEY]) or 0) == 1:
        raise RuntimeError(f"Refusing legacy backfill: authoritative v2 already exists: {PEAK_TREND_V2_KEY}")
    candidate_meta, candidate_fields = build_peak_trend_v2(payload)
    current_meta, current_fields, current_meta_raw = _load_hash_snapshot(PEAK_TREND_V2_KEY, upstash=upstash)
    if current_fields:
        meta, fields = merge_normal_v2_authoritative(
            current_meta,
            current_fields,
            candidate_meta,
            candidate_fields,
        )
    else:
        meta, fields = candidate_meta, candidate_fields
    publish_hash_snapshot_atomic(
        PEAK_TREND_V2_KEY,
        meta,
        fields,
        upstash=upstash,
        expected_meta_raw=current_meta_raw,
    )


def _merge_cv_identity_history(existing: dict, incoming: dict) -> dict:
    """Aliases can share history; never sum duplicate historical observations."""
    samples = dict(existing.get("samples") or {})
    for date, sample in (incoming.get("samples") or {}).items():
        previous = samples.get(date)
        if previous is None:
            samples[date] = sample
            continue
        old_time = str(previous.get("generated_at") or "")
        new_time = str(sample.get("generated_at") or "")
        if old_time != new_time:
            samples[date] = sample if new_time > old_time else previous
            continue
        merged = {**previous, **sample}
        for field in ("generated_at", "publicationId"):
            if sample.get(field) in (None, "") and previous.get(field) not in (None, ""):
                merged[field] = previous[field]
        for group in ("metrics", "ranks"):
            values = dict(previous.get(group) or {})
            for metric, value in (sample.get(group) or {}).items():
                if value is not None and values.get(metric) not in (None, value):
                    raise ValueError(f"Conflicting CV history for {incoming['cvKey']} on {date}: {metric}")
                if value is not None:
                    values[metric] = value
            merged[group] = values
        samples[date] = merged
    record = {**existing, **incoming, "samples": samples}
    def works_freshness(entry: dict) -> tuple[str, str, bool]:
        history = entry.get("samples") or {}
        latest = max(history, default="")
        return latest, str((history.get(latest) or {}).get("generated_at") or ""), bool(entry.get("works"))
    if existing and works_freshness(existing) > works_freshness(incoming):
        record["works"] = list(existing.get("works") or [])
    if not record.get("avatar") and existing.get("avatar"):
        record["avatar"] = existing["avatar"]
    return record


def build_cv_trend_v3(
    total_rankings: dict[str, list[dict]], paid_rankings: dict[str, list[dict]], *,
    history_date: str, generated_at: str, publication_id: str,
) -> tuple[dict, dict[str, dict]]:
    fields = {}
    platforms = {}
    for platform in ("missevan", "manbo"):
        groups = []
        for rows in (total_rankings.get(platform) or [], paid_rankings.get(platform) or []):
            keyed = {}
            for row in rows:
                key = row.get("cvKey")
                if not trend_key(key):
                    continue  # Name-only rows remain displayable, without personal history.
                if not confirmed_key(key) and not key.startswith(f"{platform}:id:"):
                    raise ValueError(f"Wrong CV trend platform: {platform}/{key}")
                if key in keyed:
                    raise ValueError(f"Duplicate CV ranking identity: {platform}/{key}")
                keyed[key] = row
            groups.append(keyed)
        totals, paid = groups
        for key in sorted(totals.keys() | paid.keys()):
            total, paid_row = totals.get(key), paid.get(key)
            row = total or paid_row
            works = {(str(w.get("platform") or platform), str(w.get("dramaId") or w.get("seriesKey"))): w
                     for item in (total, paid_row) if item for w in item.get("works") or []}
            fields[f"{platform}:{key}"] = {
                "version": 3, "cvKey": key, "cvName": row.get("cvName"),
                "avatar": row.get("avatar") or "", "works": list(works.values()),
                "samples": {history_date: {
                    "cvKey": key, "generated_at": generated_at, "publicationId": publication_id,
                    "metrics": {"totalViewCount": (total or {}).get("totalViewCount", 0),
                                "paidViewCount": (paid_row or {}).get("totalViewCount", 0)},
                    "ranks": {group: item["rank"] for group, item in (("total", total), ("paid", paid_row))
                              if item and item.get("rank") is not None},
                }},
            }
        platforms[platform] = {"updated_at": generated_at, "dates": [history_date],
                               "entityCount": sum(f.startswith(f"{platform}:") for f in fields),
                               "retentionDates": CV_TREND_V3_RETENTION_DATES}
    return {"version": 3, "kind": "cv", "cvIdentityVersion": 1, "updated_at": generated_at,
            "publicationId": publication_id, "platforms": platforms, "entityCount": len(fields)}, fields


def publish_cv_trend_v3(
    total_rankings: dict[str, list[dict]], paid_rankings: dict[str, list[dict]], *,
    cvid_map: dict, history_date: str, generated_at: str, publication_id: str,
    upstash: Callable[[list[object]], object],
) -> None:
    current_meta, current_fields, raw_meta = _load_hash_snapshot(CV_TREND_V3_KEY, upstash=upstash)
    identities = CvIdentityIndex(cvid_map)
    resolved_fields = {}
    for field, existing in current_fields.items():
        platform, _, key = field.partition(":")
        if key.startswith(f"{platform}:id:"):
            key, _, _ = identities.resolve(platform, key[len(f"{platform}:id:"):], existing.get("cvName") or "")
        record = {**existing, "cvKey": key, "samples": {
            date: {**sample, "cvKey": key} for date, sample in (existing.get("samples") or {}).items()
        }}
        if key in identities.profiles:
            record["cvName"] = identities.profiles[key][0]
        target = f"{platform}:{key}"
        resolved_fields[target] = _merge_cv_identity_history(resolved_fields.get(target) or {}, record)
    current_fields = resolved_fields
    candidate_meta, candidate_fields = build_cv_trend_v3(
        total_rankings, paid_rankings, history_date=history_date,
        generated_at=generated_at, publication_id=publication_id,
    )
    meta, fields = merge_cv_trend_authoritative(current_meta, current_fields, candidate_meta, candidate_fields)
    for record in fields.values():
        record.setdefault("works", [])
    publish_hash_snapshot_atomic(CV_TREND_V3_KEY, meta, fields, upstash=upstash, expected_meta_raw=raw_meta)


def publish_trend_v2_best_effort(label: str, publish: Callable[[], None]) -> None:
    try:
        publish()
    except Exception as exc:
        print(f"[error] failed to publish authoritative {label}: {exc}")
        raise
