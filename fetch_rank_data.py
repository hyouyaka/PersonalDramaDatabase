"""Fetch rank data from Missevan and Manbo platforms, saving to ranks.json."""

from __future__ import annotations

import argparse
import json
import os
import re
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from functools import cache
from pathlib import Path
from xml.parsers import expat

import requests

from danmaku_detail_log import EpisodeDetailLog

from archive_manager import decode_archive_payload
from platform_sync import (
    MANBO_CATALOG_NAME_ALIASES,
    MANBO_CATALOG_NAME_BY_ID,
    MISSEVAN_HEADERS,
    MISSEVAN_CATALOG_NAME_BY_ID,
    MissevanRequester,
    fetch_missevan_fallback_view_count,
    load_json,
    manbo_main_cv_display_names,
    is_numeric_drama_id,
    is_excluded_drama,
    excluded_drama_ids,
    rank_excluded_drama_ids,
    is_rank_excluded_drama,
    is_target_catalog,
    missevan_main_cv_entries,
    missevan_paid_sound_ids,
    missevan_sound_id,
    missevan_view_count,
    normalize,
    request_manbo_json,
    save_json as _save_json,
)
from upstash_v2 import (
    NORMAL_TREND_V2_KEYS,
    PEAK_TREND_V2_KEY,
    publish_normal_trend_v2,
    publish_peak_trend_v2,
    publish_rank_string,
    publish_repaired_rank_snapshot,
    publish_trend_v2_best_effort,
)

# ---------------------------------------------------------------------------
# .env loading
# ---------------------------------------------------------------------------

def load_env_file(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        item = line.strip()
        if not item or item.startswith("#") or "=" not in item:
            continue
        key, value = item.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip())


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

HERE = Path(__file__).resolve().parent
RANKS_PATH = HERE / "ranks.json"
SERIES_INFO_PATH = HERE / "drama-series-info.json"
RANK_FETCH_418_CHECKPOINT_PATH = HERE / "logs" / "rank-fetch-418-checkpoint.json"
RANK_FETCH_418_CHECKPOINT_VERSION = 1
CACHE_WINDOW = timedelta(hours=12)
RANK_TREND_RETENTION_DATES = 90
SAVE_LOCK = threading.Lock()
DANMAKU_DETAIL_LOG: EpisodeDetailLog | None = None

load_env_file(HERE / ".env")

QUEUE_KEY = "new:dramaIDs"
SERIES_INFO_KEY = "drama:series-info:v1"
PLATFORMS = ("missevan", "manbo")
ONGOING_KEYS = {
    "missevan": "ongoing:missevan",
    "manbo": "ongoing:manbo",
}


def save_json(path: Path, data) -> None:
    with SAVE_LOCK:
        _save_json(path, data)


def configure_episode_detail_log() -> None:
    global DANMAKU_DETAIL_LOG
    DANMAKU_DETAIL_LOG = None
    if os.environ.get("DRAMA_DANMAKU_DETAIL_LOG") != "1":
        return
    try:
        DANMAKU_DETAIL_LOG = EpisodeDetailLog(
            Path(os.environ.get("DRAMA_DANMAKU_LOG_DIR") or HERE / "logs"),
            os.environ.get("DRAMA_DANMAKU_LOG_DATE") or datetime.now(timezone.utc).date().isoformat(),
            os.environ.get("DRAMA_DANMAKU_RUN_ID") or uuid.uuid4().hex,
        )
        print(f"[details] run_id={DANMAKU_DETAIL_LOG.run_id} file={DANMAKU_DETAIL_LOG.path}")
    except (OSError, ValueError) as exc:
        print(f"[WARN] episode detail log unavailable: {exc}")


def record_episode_detail(platform: str, drama_id: str, episode_id: str, title: str,
                          fetched_count: int | None, complete: bool) -> None:
    if DANMAKU_DETAIL_LOG is not None:
        DANMAKU_DETAIL_LOG.record(platform, drama_id, episode_id, title, fetched_count, complete)


def _parse_iso_datetime(value: object) -> datetime:
    parsed = datetime.fromisoformat(str(value))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def save_418_checkpoint_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        temp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp_path, path)
    finally:
        if temp_path.exists():
            temp_path.unlink()


def discard_418_checkpoint(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def clear_418_checkpoint_after_publish(path: Path) -> bool:
    if not path.exists():
        return False
    discard_418_checkpoint(path)
    print("  [checkpoint] completed and removed saved HTTP 418 progress")
    return True


def checkpoint_invocation(active_platforms: tuple[str, ...] | list[str], *, skip_danmaku: bool, force: bool) -> dict:
    return {
        "platforms": list(active_platforms),
        "skip_danmaku": bool(skip_danmaku),
        "force": bool(force),
    }


def build_418_checkpoint(
    store: dict,
    progress: dict,
    invocation: dict,
    *,
    resume_hours: float,
    first_rate_limited_at: str | None = None,
    now: datetime | None = None,
) -> dict:
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    first = _parse_iso_datetime(first_rate_limited_at) if first_rate_limited_at else current
    return {
        "version": RANK_FETCH_418_CHECKPOINT_VERSION,
        "reason": "HTTP_418",
        "first_rate_limited_at": first.isoformat(),
        "updated_at": current.isoformat(),
        "expires_at": (first + timedelta(hours=resume_hours)).isoformat(),
        "invocation": invocation,
        "store": store,
        "progress": progress,
    }


def load_418_checkpoint(
    path: Path,
    *,
    resume_hours: float,
    expected_platforms: tuple[str, ...] | list[str],
    skip_danmaku: bool,
    now: datetime | None = None,
) -> dict | None:
    if resume_hours <= 0 or not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or payload.get("version") != RANK_FETCH_418_CHECKPOINT_VERSION:
            raise ValueError("unsupported checkpoint version")
        if payload.get("reason") != "HTTP_418":
            raise ValueError("unexpected checkpoint reason")
        invocation = payload.get("invocation")
        progress = payload.get("progress")
        store = payload.get("store")
        if not isinstance(invocation, dict) or not isinstance(progress, dict) or not isinstance(store, dict):
            raise ValueError("missing checkpoint data")
        required_progress_keys = {
            "missevan": ("target_ids", "pending_ids", "danmaku_ids", "deferred_danmaku_ids"),
            "manbo": ("target_ids", "pending_ids", "danmaku_ids"),
        }
        for platform, keys in required_progress_keys.items():
            section = progress.get(platform)
            if not isinstance(section, dict) or any(not isinstance(section.get(key), list) for key in keys):
                raise ValueError(f"invalid {platform} checkpoint progress")
        retry_ids = progress["missevan"].get("danmaku_retry_ids", [])
        if not isinstance(retry_ids, list) or any(not isinstance(drama_id, str) for drama_id in retry_ids):
            raise ValueError("invalid missevan checkpoint danmaku retry progress")
        if invocation.get("platforms") != list(expected_platforms) or bool(invocation.get("skip_danmaku")) != bool(skip_danmaku):
            print("  [checkpoint] incompatible invocation; discarding saved 418 progress")
            discard_418_checkpoint(path)
            return None
        first = _parse_iso_datetime(payload.get("first_rate_limited_at"))
        expires = first + timedelta(hours=resume_hours)
        current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        if current > expires:
            print("  [checkpoint] saved 418 progress expired; starting a full refresh")
            discard_418_checkpoint(path)
            return None
        payload["expires_at"] = expires.isoformat()
        print(f"  [checkpoint] resuming 418 progress saved at {first.isoformat()}")
        return payload
    except Exception as exc:
        print(f"  [checkpoint] invalid saved 418 progress; discarding: {exc}")
        discard_418_checkpoint(path)
        return None


def env_int(name: str, default: int) -> int:
    value = os.environ.get(name)
    if value in (None, ""):
        return default
    try:
        return int(value)
    except ValueError:
        return default


def env_float(name: str, default: float) -> float:
    value = os.environ.get(name)
    if value in (None, ""):
        return default
    try:
        return float(value)
    except ValueError:
        return default

# -- Missevan rank definitions ---------------------------------------------
# key -> (type, sub_type, display_name, fetch_limit, danmaku_limit)
MISSEVAN_RANKS = {
    "new_daily":          (1, 1, "新品日榜", 30, 30),
    "new_weekly":         (1, 2, "新品周榜", 30, 30),
    "popular_weekly":     (2, 2, "人气周榜", 50, 30),
    "popular_monthly":    (2, 3, "人气月榜", 50, 30),
    "bestseller_weekly":  (9, 2, "畅销周榜", 50, 30),
    "bestseller_monthly": (9, 3, "畅销月榜", 50, 30),
}

MISSEVAN_DANMAKU_NOT_REQUIRED = "无需抓取"

# -- Manbo rank definitions (key -> (rankId, display_name, limit, value_field))
MANBO_RANKS = {
    "hot":               (0, "热播榜",       20,   "hotValue"),
    "box_office_total":  (7, "票房榜总榜",    None, "hotValue"),
    "box_office_member": (8, "票房榜会员剧榜", None, "hotValue"),
    "box_office_paid":   (9, "票房榜付费剧榜", None, "hotValue"),
    "diamond_monthly":   (5, "钻石榜月榜",    20,   "diamondValue"),
    "peak":              (4, "巅峰榜",       50,   "hotValue"),
}

MANBO_DANMAKU_PAGE_SIZE = 200
MANBO_DANMAKU_PAGE_CONCURRENCY = env_int("MANBO_DANMAKU_PAGE_CONCURRENCY", 24)
MANBO_DANMAKU_DRAMA_CONCURRENCY = 1
MANBO_DANMAKU_REQUEST_RETRIES = 3
MANBO_DANMAKU_SHORT_PAGE_RETRIES = env_int("MANBO_DANMAKU_SHORT_PAGE_RETRIES", 4)
MANBO_DANMAKU_SHORT_PAGE_RETRY_DELAY = env_float("MANBO_DANMAKU_SHORT_PAGE_RETRY_DELAY", 1.2)
DANMAKU_DRAMA_RETRY_ATTEMPTS = 3
MANBO_DANMAKU_LOW_VALUE_RATIO = 0.02
MANBO_WEB_API_BASE_URLS = (
    "https://manbo.kilaaudio.com",
    "https://www.kilamanbo.com",
)
# Keep the retired host documented, but never request it during normal fetching.
MANBO_ACTIVE_WEB_API_BASE_URL = MANBO_WEB_API_BASE_URLS[0]
MANBO_SET_LIST_FIELDS = (
    "setRespList",
    "radioDramaSetRespList",
    "dramaSetRespList",
    "sets",
)


class DanmakuRefreshError(RuntimeError):
    """Raised when a drama-level danmaku refresh should be retried."""


class RejectedDramaRecord(RuntimeError):
    """Raised when platform detail proves an ID is outside the supported libraries."""


def manbo_set_list_is_known(payload: dict) -> bool:
    """An explicit zero online count also proves an omitted set list is empty."""
    if any(isinstance(payload.get(field), list) for field in MANBO_SET_LIST_FIELDS):
        return True
    count = payload.get("onlineSetCount")
    return (
        type(count) in (int, str)
        and count in (0, "0")
        and all(payload.get(field) is None for field in MANBO_SET_LIST_FIELDS)
    )


def validate_manbo_web_response(path: str, data: object) -> dict:
    """Reject successful HTTP responses that are not usable Manbo Web API payloads."""
    if not isinstance(data, dict):
        raise RuntimeError(f"invalid Manbo Web API response type: {type(data).__name__}")

    if "code" in data:
        try:
            business_code = int(data["code"])
        except (TypeError, ValueError) as exc:
            raise RuntimeError(f"invalid Manbo Web API business code: {data['code']!r}") from exc
        if business_code != 200:
            message = data.get("msg") or data.get("message") or "unknown error"
            raise RuntimeError(f"Manbo Web API business failure: code={business_code}, message={message}")

    payload = data.get("data")
    if not isinstance(payload, dict):
        payload = data.get("b")
    if not isinstance(payload, dict):
        raise RuntimeError("invalid Manbo Web API response: missing object payload")

    endpoint_path = path.split("?", 1)[0].rstrip("/")
    if endpoint_path.endswith("/getDanmaKuPgList"):
        entries = payload.get("list")
        if "count" not in payload or not isinstance(entries, list):
            raise RuntimeError("invalid Manbo danmaku response: expected count and list")
        try:
            if int(payload["count"]) < 0:
                raise ValueError
        except (TypeError, ValueError) as exc:
            raise RuntimeError(f"invalid Manbo danmaku count: {payload.get('count')!r}") from exc
    elif endpoint_path.endswith("/dramaDetail"):
        if not manbo_set_list_is_known(payload):
            raise RuntimeError(
                "invalid Manbo drama detail response: expected a supported set list field"
            )

    return data


def request_manbo_web_json(path: str, *, request_json) -> dict:
    """Request the current Manbo Web API host without the retired fallback."""
    normalized_path = "/" + path.lstrip("/")
    url = f"{MANBO_ACTIVE_WEB_API_BASE_URL}{normalized_path}"
    try:
        data = request_json(url)
        return validate_manbo_web_response(normalized_path, data)
    except Exception as exc:
        raise RuntimeError(f"Manbo Web API failed: {url}: {exc}") from exc

# ---------------------------------------------------------------------------
# Upstash helpers (adapted from sync_new_drama_ids.py)
# ---------------------------------------------------------------------------

def upstash_request(command: list[object]) -> object:
    url = os.environ.get("UPSTASH_REDIS_REST_URL", "").rstrip("/")
    token = os.environ.get("UPSTASH_REDIS_REST_TOKEN", "")
    if not url or not token:
        raise RuntimeError("Missing UPSTASH_REDIS_REST_URL or UPSTASH_REDIS_REST_TOKEN in environment.")
    response = requests.post(
        url,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        json=command,
        timeout=120,
    )
    response.raise_for_status()
    payload = response.json()
    if "error" in payload:
        raise RuntimeError(str(payload["error"]))
    return payload.get("result")


def load_queue() -> dict[str, list[str]]:
    raw = upstash_request(["GET", QUEUE_KEY])
    if raw in (None, ""):
        return {"manbo": [], "missevan": []}
    if isinstance(raw, str):
        data = json.loads(raw)
    elif isinstance(raw, dict):
        data = raw
    else:
        raise RuntimeError(f"Unsupported payload type for {QUEUE_KEY}: {type(raw).__name__}")
    return {
        "manbo": list(dict.fromkeys(str(i) for i in (data.get("manbo") or []))),
        "missevan": list(dict.fromkeys(str(i) for i in (data.get("missevan") or []))),
    }


def save_queue(queue: dict[str, list[str]]) -> None:
    payload = json.dumps(queue, ensure_ascii=False)
    result = upstash_request(["SET", QUEUE_KEY, payload])
    if result != "OK":
        raise RuntimeError(f"Failed to update {QUEUE_KEY}: {result!r}")
    print(f"[ok] updated queue: manbo={len(queue.get('manbo', []))}, missevan={len(queue.get('missevan', []))}")


def append_new_drama_ids_atomic(missevan_ids: list[str], manbo_ids: list[str]) -> None:
    """Atomically merge new drama IDs into Upstash queue."""
    if not missevan_ids and not manbo_ids:
        return
    invalid_missevan = [str(value) for value in missevan_ids if not is_numeric_drama_id(value)]
    invalid_manbo = [str(value) for value in manbo_ids if not is_numeric_drama_id(value)]
    if invalid_missevan or invalid_manbo:
        print(
            "[warn] ignored invalid drama IDs:",
            f"missevan={invalid_missevan}",
            f"manbo={invalid_manbo}",
        )
    missevan_ids = [str(value) for value in missevan_ids if is_numeric_drama_id(value) and not is_excluded_drama("missevan", value)]
    manbo_ids = [str(value) for value in manbo_ids if is_numeric_drama_id(value) and not is_excluded_drama("manbo", value)]
    if not missevan_ids and not manbo_ids:
        return
    script = r'''
local raw = redis.call("GET", KEYS[1])
local queue = {missevan = {}, manbo = {}}
if raw and raw ~= false and raw ~= "" then
  queue = cjson.decode(raw)
  queue["missevan"] = queue["missevan"] or {}
  queue["manbo"] = queue["manbo"] or {}
end

local function merge(field, additions_json, exclusions_json)
  local blocked = {}
  for _, value in ipairs(cjson.decode(exclusions_json)) do
    blocked[tostring(value)] = true
  end
  local seen = {}
  local merged = {}
  for _, value in ipairs(queue[field] or {}) do
    local text = tostring(value)
    if string.match(text, "^%d+$") and not seen[text] and not blocked[text] then
      seen[text] = true
      table.insert(merged, text)
    end
  end
  for _, value in ipairs(cjson.decode(additions_json)) do
    local text = tostring(value)
    if string.match(text, "^%d+$") and not seen[text] and not blocked[text] then
      seen[text] = true
      table.insert(merged, text)
    end
  end
  queue[field] = merged
end

merge("missevan", ARGV[3], ARGV[1])
merge("manbo", ARGV[4], ARGV[2])
local payload = cjson.encode(queue)
redis.call("SET", KEYS[1], payload)
return payload
'''
    raw = upstash_request([
        "EVAL",
        script,
        1,
        QUEUE_KEY,
        json.dumps(sorted(excluded_drama_ids("missevan"))),
        json.dumps(sorted(excluded_drama_ids("manbo"))),
        json.dumps([str(value) for value in missevan_ids], ensure_ascii=False),
        json.dumps([str(value) for value in manbo_ids], ensure_ascii=False),
    ])
    updated = json.loads(raw) if isinstance(raw, str) else (raw or {})
    print(
        f"[ok] updated queue: manbo={len(updated.get('manbo', []))}, "
        f"missevan={len(updated.get('missevan', []))}"
    )


def clear_library_excluded_maincvs(store: dict) -> None:
    """Keep ranked content but never bind lead CVs to admission-excluded IDs."""
    for platform in PLATFORMS:
        dramas = (store.get(platform) or {}).get("dramas")
        if isinstance(dramas, dict):
            for drama_id, entry in dramas.items():
                if is_excluded_drama(platform, drama_id) and isinstance(entry, dict):
                    entry["maincvs"] = None


def upload_full_ranks(store: dict) -> None:
    """Upload complete merged ranks under the latest full-rank key."""
    public_store = json.loads(json.dumps(store, ensure_ascii=False))
    clear_library_excluded_maincvs(public_store)
    public_meta = public_store.get("_meta") or {}
    capture_started_at = public_meta.pop("_metric_capture_started_at", None)
    if capture_started_at:
        # Backfill must use the same capture window as the original publication.
        public_meta["capture_started_at"] = capture_started_at
    for platform in PLATFORMS:
        dramas = (public_store.get(platform) or {}).get("dramas") or {}
        for entry in dramas.values():
            if isinstance(entry, dict):
                entry.pop("_metric_fetched_at", None)
                entry.pop("_danmaku_uid_unavailable_at", None)
    payload = json.dumps(public_store, ensure_ascii=False)
    publish_rank_string("ranks:latest", public_store, scope="normal", upstash=upstash_request)
    print(f"[ok] uploaded merged ranks to Upstash ({len(payload)} bytes)")


def decode_upstash_json(raw: object, default: object = None) -> object:
    if raw in (None, ""):
        return default
    if isinstance(raw, str):
        return json.loads(raw)
    return raw


def load_remote_full_ranks() -> dict | None:
    payload = decode_upstash_json(upstash_request(["GET", "ranks:latest"]))
    return payload if isinstance(payload, dict) else None


def load_series_info() -> dict:
    payload = _load_upstash_json(SERIES_INFO_KEY)
    if isinstance(payload, dict):
        print(f"  [upstash] loaded {SERIES_INFO_KEY}")
        return payload
    print(f"  [local backup] loaded series info from {SERIES_INFO_PATH}")
    return load_json(SERIES_INFO_PATH, {})


def upload_rank_outputs(
    store: dict,
    platforms: tuple[str, ...] | list[str],
    *,
    archived_by_platform: dict[str, set[str]] | None = None,
    include_rank_samples: bool = True,
    include_peak_trend: bool = True,
) -> dict:
    filter_archived_dramas(store, archived_by_platform=archived_by_platform)
    generated_at = now_iso()
    history_date = generated_at[:10]
    payloads = build_rank_snapshot_payloads(
        store,
        platforms=platforms,
        history_date=history_date,
        generated_at=generated_at,
    )
    if include_peak_trend and "missevan" in platforms:
        upload_missevan_peak_trend(
            store,
            history_date=history_date,
            generated_at=generated_at,
        )
    for platform in platforms:
        snapshot = payloads[platform]
        list_payload = snapshot["list"]
        if not include_rank_samples:
            list_payload = {**list_payload, "ranks": {}}
        upload_rank_trend_snapshot(
            platform,
            history_date,
            snapshot["metrics"],
            list_payload,
            generated_at=generated_at,
            rank_sample_captured=include_rank_samples,
        )
    upload_full_ranks(store)
    return store


def load_initial_rank_store() -> dict:
    try:
        remote = load_remote_full_ranks()
        if isinstance(remote, dict):
            print("  [upstash] loaded initial ranks store from ranks:latest")
            return sanitize_rank_store(remote)
    except Exception as exc:
        print(f"  [upstash] WARN: failed to load remote initial ranks store: {exc}")

    store = load_json(RANKS_PATH, None)
    if store is not None:
        print(f"  [local] loaded initial ranks store from {RANKS_PATH}")
        return sanitize_rank_store(store)
    print("  [local] no ranks.json found; initializing empty ranks store")
    return sanitize_rank_store(init_ranks_store())


def _coerce_rank_item(item: object, position: int) -> dict:
    row: dict[str, object] = {"position": position}
    if isinstance(item, dict):
        source_position = safe_int(item.get("position"), position)
        if source_position > 0:
            row["position"] = source_position
        drama_id = item.get("dramaId") or item.get("drama_id")
        drama_ids = item.get("dramaIds") or item.get("drama_ids")
        title = item.get("name") or item.get("title")
        if drama_id is not None:
            row["drama_id"] = str(drama_id)
        if drama_ids:
            row["drama_ids"] = [str(value) for value in drama_ids]
        if title:
            row["title"] = str(title)
            row["series_key"] = str(title)
        for value_name in ("hotValue", "diamondValue", "view_count"):
            if value_name in item:
                row["rank_value"] = item.get(value_name)
                row["rank_value_name"] = value_name
                break
        row["raw"] = item
        return row
    row["drama_id"] = str(item)
    row["raw"] = item
    return row


def _build_rank_list_payload(store: dict, platform: str, history_date: str, generated_at: str) -> dict:
    rank_payload: dict[str, object] = {}
    for rank_key, rank in (store.get(platform, {}).get("ranks") or {}).items():
        if platform == "missevan" and rank_key == "peak":
            continue
        items = rank.get("items") or []
        rank_payload[rank_key] = {
            "name": rank.get("name", rank_key),
            "fetched_at": rank.get("fetched_at"),
            "rankId": rank.get("rankId"),
            "unitName": rank.get("unitName"),
            "items": [
                _coerce_rank_item(item, position)
                for position, item in enumerate(items, 1)
            ],
        }
    return {
        "version": 1,
        "date": history_date,
        "platform": platform,
        "generated_at": generated_at,
        "ranks": rank_payload,
    }


def was_fetched_for_snapshot(store: dict, captured_at: object, history_date: str, generated_at: str) -> bool:
    if not captured_at:
        return False
    meta = store.get("_meta") or {}
    capture_started_at = meta.get("_metric_capture_started_at") or meta.get("capture_started_at")
    if not capture_started_at:
        return str(captured_at)[:10] == history_date
    try:
        return (
            _parse_iso_datetime(capture_started_at)
            <= _parse_iso_datetime(captured_at)
            <= _parse_iso_datetime(generated_at)
        )
    except (TypeError, ValueError):
        return False


def _build_metric_payload(store: dict, platform: str, history_date: str, generated_at: str) -> dict:
    metric_fields = (
        "name",
        "view_count",
        "danmaku_uid_count",
        "favorite_count",
        "subscription_num",
        "reward_num",
        "reward_total",
        "pay_count",
        "diamond_value",
        "cover",
        "maincvs",
        "catalogName",
        "payStatus",
        "createTime",
        "updated_at",
        "fetched_at",
    )
    dramas: dict[str, dict] = {}
    for drama_id, entry in (store.get(platform, {}).get("dramas") or {}).items():
        if not isinstance(entry, dict):
            continue
        metric_entry = {
            field: entry.get(field)
            for field in metric_fields
            if field in entry
        }
        fetched_at = entry.get("_metric_fetched_at")
        fetched_at = fetched_at if isinstance(fetched_at, dict) else {}
        for field in TREND_METRIC_FIELDS:
            captured_at = fetched_at.get(field)
            captured_this_run = was_fetched_for_snapshot(store, captured_at, history_date, generated_at)
            metric_entry[field] = entry.get(field) if captured_this_run else None
        if entry.get("danmaku_uid_count") is None and was_fetched_for_snapshot(
            store, entry.get("_danmaku_uid_unavailable_at"), history_date, generated_at
        ):
            metric_entry["danmaku_uid_unavailable"] = True
        dramas[str(drama_id)] = metric_entry
    return {
        "version": 1,
        "date": history_date,
        "platform": platform,
        "generated_at": generated_at,
        "dramas": dramas,
    }


TREND_METRIC_FIELDS = (
    "view_count",
    "danmaku_uid_count",
    "PaidEpisodesCount",
    "favorite_count",
    "subscription_num",
    "reward_num",
    "reward_total",
    "pay_count",
    "diamond_value",
)


def mark_metric_fetched(entry: dict, field: str, *, fetched_at: str | None = None) -> None:
    """Remember when this metric was actually fetched, including across 418 checkpoints."""
    if field not in TREND_METRIC_FIELDS:
        raise ValueError(f"Unsupported trend metric: {field}")
    if field == "danmaku_uid_count":
        entry.pop("_danmaku_uid_unavailable_at", None)
    markers = entry.setdefault("_metric_fetched_at", {})
    if not isinstance(markers, dict):
        markers = {}
        entry["_metric_fetched_at"] = markers
    markers[field] = fetched_at or now_iso()


def assign_fetched_metric(entry: dict, field: str, value: object) -> None:
    """Keep the last successful value and marker together when a retry lacks data."""
    if value is None:
        entry.setdefault(field, 0)
        return
    entry[field] = value
    mark_metric_fetched(entry, field)


def record_unknown_paid_episode_count(entry: dict) -> None:
    entry["PaidEpisodesCount"] = None
    markers = entry.get("_metric_fetched_at")
    if isinstance(markers, dict):
        markers.pop("PaidEpisodesCount", None)


def record_unavailable_danmaku_count(entry: dict, *, keep_not_required: bool = True) -> None:
    if keep_not_required and is_missevan_danmaku_not_required(entry.get("danmaku_uid_count")):
        return
    entry["danmaku_uid_count"] = None
    entry["_danmaku_uid_unavailable_at"] = now_iso()
    markers = entry.get("_metric_fetched_at")
    if isinstance(markers, dict):
        markers.pop("danmaku_uid_count", None)

TREND_DRAMA_FIELDS = (
    "cover",
    "maincvs",
    "catalogName",
    "payStatus",
    "createTime",
    "updated_at",
)

DANMAKU_REPAIR_COPY_FIELDS = (
    "name",
    "view_count",
    "favorite_count",
    "subscription_num",
    "reward_num",
    "reward_total",
    "pay_count",
    "diamond_value",
    "cover",
    "maincvs",
    "catalogName",
    "payStatus",
    "createTime",
    "updated_at",
    "fetched_at",
)


def _trend_metrics_from_entry(entry: dict) -> dict:
    return {
        field: entry.get(field)
        for field in TREND_METRIC_FIELDS
        if field in entry
    }


def _copy_trend_drama_fields(target: dict, source: dict) -> None:
    for field in TREND_DRAMA_FIELDS:
        value = source.get(field)
        if value in (None, ""):
            continue
        if isinstance(value, list) and not value:
            continue
        target[field] = value


def _rank_item_drama_ids(item: object) -> list[str]:
    if not isinstance(item, dict):
        return [str(item)] if item not in (None, "") else []
    ids = item.get("dramaIds") or item.get("drama_ids")
    if ids:
        return [str(value) for value in ids if value not in (None, "")]
    single = item.get("dramaId") or item.get("drama_id") or item.get("id")
    return [str(single)] if single not in (None, "") else []


def remove_drama_ids_from_rank_items(store: dict, platform: str, drama_ids: set[str]) -> None:
    if not drama_ids:
        return
    ranks = (store.get(platform) or {}).get("ranks") or {}
    for rank in ranks.values():
        if not isinstance(rank, dict):
            continue
        kept: list[object] = []
        for item in rank.get("items") or []:
            if isinstance(item, dict):
                list_key = "dramaIds" if "dramaIds" in item else "drama_ids" if "drama_ids" in item else None
                if list_key is not None:
                    filtered = [value for value in (item.get(list_key) or []) if str(value) not in drama_ids]
                    if filtered:
                        kept.append({**item, list_key: filtered})
                    continue
            if not (set(_rank_item_drama_ids(item)) & drama_ids):
                kept.append(item)
        rank["items"] = kept


def _rank_badges_by_drama(platform: str, list_payload: dict | None) -> dict[str, list[dict]]:
    if not isinstance(list_payload, dict):
        return {}
    ranks = list_payload.get("ranks")
    if not isinstance(ranks, dict):
        return {}
    badges: dict[str, list[dict]] = {}
    for rank_key, rank in ranks.items():
        rank_key_text = str(rank_key)
        if platform == "missevan" and rank_key_text == "peak":
            continue
        if not isinstance(rank, dict):
            continue
        rank_name = str(rank.get("name") or rank_key_text)
        for fallback_position, item in enumerate(rank.get("items") or [], 1):
            if not isinstance(item, dict):
                continue
            position = item.get("position") or fallback_position
            badge = {
                "key": rank_key_text,
                "name": rank_name,
                "position": safe_int(position, fallback_position),
            }
            for drama_id in _rank_item_drama_ids(item):
                badges.setdefault(drama_id, []).append(dict(badge))
    return badges


def build_rank_trend_payload(
    current: dict | None,
    platform: str,
    history_date: str,
    metrics_payload: dict | None,
    list_payload: dict | None,
    *,
    generated_at: str,
    pruned_dates: list[str] | tuple[str, ...] | set[str] = (),
    rank_sample_captured: bool = True,
) -> dict:
    if platform not in PLATFORMS:
        raise ValueError(f"Unsupported platform: {platform}")

    payload = current if isinstance(current, dict) else {}
    pruned = {str(value) for value in pruned_dates if value not in (None, "")}
    dates = {
        str(value)
        for value in (payload.get("dates") or [])
        if value not in (None, "") and str(value) not in pruned
    }

    dramas: dict[str, dict] = {}
    for drama_id, entry in (payload.get("dramas") or {}).items():
        if not isinstance(entry, dict):
            continue
        samples = {
            str(date_key): sample
            for date_key, sample in (entry.get("samples") or {}).items()
            if str(date_key) not in pruned
        }
        if not samples:
            continue
        drama_id_text = str(entry.get("id") or drama_id)
        copied = {
            "id": drama_id_text,
            "name": str(entry.get("name") or drama_id_text),
            "samples": samples,
        }
        _copy_trend_drama_fields(copied, entry)
        dramas[drama_id_text] = copied

    metric_dramas = metrics_payload.get("dramas") if isinstance(metrics_payload, dict) else None
    if isinstance(metric_dramas, dict) and metric_dramas:
        rank_badges = _rank_badges_by_drama(platform, list_payload)
        sample_generated_at = str(
            (metrics_payload or {}).get("generated_at")
            or (list_payload or {}).get("generated_at")
            or generated_at
        )
        for drama_id, metric_entry in metric_dramas.items():
            if not isinstance(metric_entry, dict):
                continue
            drama_id_text = str(drama_id)
            metric_values = _trend_metrics_from_entry(metric_entry)
            has_rank_record = rank_sample_captured and bool(rank_badges.get(drama_id_text))
            danmaku_unavailable = metric_entry.get("danmaku_uid_unavailable") is True
            has_collected_metric = danmaku_unavailable or any(value is not None for value in metric_values.values())
            if not has_rank_record and not has_collected_metric:
                continue
            entry = dramas.get(
                drama_id_text,
                {
                    "id": drama_id_text,
                    "name": str(metric_entry.get("name") or drama_id_text),
                    "samples": {},
                },
            )
            entry["id"] = drama_id_text
            entry["name"] = str(metric_entry.get("name") or entry.get("name") or drama_id_text)
            _copy_trend_drama_fields(entry, metric_entry)
            entry.setdefault("samples", {})
            entry["samples"][history_date] = {
                "generated_at": sample_generated_at,
                "metrics": metric_values,
                "ranks": rank_badges.get(drama_id_text, []) if rank_sample_captured else None,
                **({"danmaku_uid_unavailable": True} if danmaku_unavailable else {}),
            }
            dramas[drama_id_text] = entry

    dates = {
        str(sample_date)
        for entry in dramas.values()
        for sample_date in (entry.get("samples") or {})
    }
    kept_dates = set(sorted(dates)[-RANK_TREND_RETENTION_DATES:])
    for drama_id, entry in list(dramas.items()):
        entry["samples"] = {
            sample_date: sample
            for sample_date, sample in entry["samples"].items()
            if sample_date in kept_dates
        }
        if not entry["samples"]:
            dramas.pop(drama_id)

    return {
        "version": 1,
        "platform": platform,
        "updated_at": generated_at,
        "dates": sorted(kept_dates),
        "dramas": dramas,
    }


def upload_rank_trend_snapshot(
    platform: str,
    history_date: str,
    metrics_payload: dict | None,
    list_payload: dict | None,
    *,
    generated_at: str,
    pruned_dates: list[str] | tuple[str, ...] | set[str] = (),
    rank_sample_captured: bool = True,
) -> dict:
    v2_payload = build_rank_trend_payload(
        None,
        platform,
        history_date,
        metrics_payload if isinstance(metrics_payload, dict) else None,
        list_payload if isinstance(list_payload, dict) else None,
        generated_at=generated_at,
        pruned_dates=pruned_dates,
        rank_sample_captured=rank_sample_captured,
    )
    publish_trend_v2_best_effort(
        NORMAL_TREND_V2_KEYS[platform],
        lambda: publish_normal_trend_v2(platform, v2_payload, upstash=upstash_request),
    )
    return v2_payload


def build_missevan_peak_trend_payload(
    current: dict | None,
    store: dict,
    history_date: str,
    generated_at: str,
    *,
    pruned_dates: list[str] | tuple[str, ...] | set[str],
) -> dict:
    """Merge one Missevan peak rank snapshot into the long-lived trend payload."""
    payload = current if isinstance(current, dict) else {}
    dates = {str(value) for value in (payload.get("dates") or []) if value not in (None, "")}
    pruned = {str(value) for value in pruned_dates if value not in (None, "")}
    dates.difference_update(pruned)
    dates.add(history_date)

    series_payload: dict[str, dict] = {}
    for name, entry in (payload.get("series") or {}).items():
        if not isinstance(entry, dict):
            continue
        samples = {
            str(date_key): sample
            for date_key, sample in (entry.get("samples") or {}).items()
            if str(date_key) not in pruned
        }
        if not samples:
            continue
        copied = dict(entry)
        copied["name"] = str(copied.get("name") or name)
        copied["samples"] = samples
        series_payload[str(name)] = copied

    peak_rank = (store.get("missevan", {}).get("ranks") or {}).get("peak") or {}
    fetched_at = peak_rank.get("fetched_at")
    peak_captured_today = was_fetched_for_snapshot(store, fetched_at, history_date, generated_at)
    if not peak_captured_today:
        for entry in series_payload.values():
            samples = entry.setdefault("samples", {})
            samples[history_date] = {
                "view_count": None,
                "position": None,
                "fetched_at": None,
            }
    for position, item in enumerate(peak_rank.get("items") or [], 1):
        if not peak_captured_today:
            break
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        entry = series_payload.get(name, {"name": name, "samples": {}})
        entry["name"] = name
        entry["dramaIds"] = [str(value) for value in (item.get("dramaIds") or item.get("drama_ids") or [])]
        entry["cvs"] = [str(value) for value in (item.get("cvs") or [])]
        entry["cover"] = item.get("cover", "")
        view_count = item.get("view_count")
        entry.setdefault("samples", {})
        entry["samples"][history_date] = {
            "view_count": None if view_count is None else safe_int(view_count),
            "position": position,
            "fetched_at": fetched_at,
        }
        series_payload[name] = entry

    kept_dates = set(sorted(dates)[-RANK_TREND_RETENTION_DATES:])
    for name, entry in list(series_payload.items()):
        entry["samples"] = {
            sample_date: sample
            for sample_date, sample in (entry.get("samples") or {}).items()
            if sample_date in kept_dates
        }
        if not entry["samples"]:
            series_payload.pop(name)

    return {
        "version": 1,
        "platform": "missevan",
        "rank": "peak",
        "metric": "view_count",
        "updated_at": generated_at,
        "dates": sorted(kept_dates),
        "series": series_payload,
    }


def upload_missevan_peak_trend(
    store: dict,
    *,
    history_date: str,
    generated_at: str,
    pruned_dates: list[str] | tuple[str, ...] | set[str] = (),
) -> dict:
    v2_payload = build_missevan_peak_trend_payload(
        None,
        store,
        history_date,
        generated_at,
        pruned_dates=pruned_dates,
    )
    publish_trend_v2_best_effort(
        PEAK_TREND_V2_KEY,
        lambda: publish_peak_trend_v2(v2_payload, upstash=upstash_request),
    )
    return v2_payload


def _history_date_from_store_meta(store: dict) -> tuple[str, str]:
    """Use UTC dates, matching daily trend publication and capture checks."""
    updated_at = str((store.get("_meta") or {}).get("updated_at") or now_iso())
    try:
        return _parse_iso_datetime(updated_at).date().isoformat(), updated_at
    except ValueError:
        return updated_at[:10], updated_at


def backfill_missevan_peak_trend_from_latest() -> str:
    latest = _load_upstash_json("ranks:latest")
    if not isinstance(latest, dict):
        raise RuntimeError("Unable to load ranks:latest for peak trend backfill.")
    filter_archived_dramas(latest)
    history_date, generated_at = _history_date_from_store_meta(latest)
    upload_missevan_peak_trend(
        latest,
        history_date=history_date,
        generated_at=generated_at,
        pruned_dates=(),
    )
    return history_date


def build_rank_snapshot_payloads(
    store: dict,
    *,
    platforms: tuple[str, ...] | list[str] = PLATFORMS,
    history_date: str | None = None,
    generated_at: str | None = None,
) -> dict[str, dict[str, dict]]:
    generated = generated_at or now_iso()
    if history_date is None:
        history_date = generated[:10]
    payloads: dict[str, dict[str, dict]] = {}
    for platform in platforms:
        payloads[platform] = {
            "list": _build_rank_list_payload(store, platform, history_date, generated),
            "metrics": _build_metric_payload(store, platform, history_date, generated),
        }
    return payloads


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def is_stale(fetched_at: str | None, force: bool) -> bool:
    """Return True if the entry should be refreshed."""
    if force or not fetched_at:
        return True
    try:
        fetched = datetime.fromisoformat(fetched_at)
        return datetime.now(timezone.utc) - fetched > CACHE_WINDOW
    except (ValueError, TypeError):
        return True


def select_stale_ids(drama_ids: set[str], existing_dramas: dict, *, force: bool) -> tuple[set[str], int]:
    to_update: set[str] = set()
    skipped = 0
    for did in drama_ids:
        drama_id = str(did)
        existing = existing_dramas.get(drama_id, {}) if isinstance(existing_dramas, dict) else {}
        if is_stale(existing.get("fetched_at") if isinstance(existing, dict) else None, force):
            to_update.add(drama_id)
        else:
            skipped += 1
    return to_update, skipped


def should_refresh_only_danmaku_entry(entry: dict | None, *, force: bool) -> bool:
    """Return True when only-danmaku mode should refresh one existing metric entry."""
    if isinstance(entry, dict) and is_missevan_danmaku_not_required(entry.get("danmaku_uid_count")):
        return False
    if force:
        return True
    if not isinstance(entry, dict):
        return True

    count_value = entry.get("danmaku_uid_count")
    if count_value in (None, ""):
        return True
    try:
        if int(count_value) <= 0:
            return True
    except (TypeError, ValueError):
        return True

    return is_stale(entry.get("fetched_at"), False)


def sanitize_rank_store(store: dict) -> dict:
    manbo_dramas = (store.get("manbo") or {}).get("dramas")
    if isinstance(manbo_dramas, dict):
        for entry in manbo_dramas.values():
            if isinstance(entry, dict):
                entry.pop("danmaku_paid_episode_count", None)
    return store


def safe_int(value: object, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def retry_failed_danmaku_ids(
    platform: str,
    failed_ids: set[str] | list[str],
    refresh_one,
    *,
    mark_failed=None,
    max_attempts: int = DANMAKU_DRAMA_RETRY_ATTEMPTS,
) -> set[str]:
    """Retry failed drama-level danmaku refreshes and return IDs still failing."""
    remaining = {str(value) for value in failed_ids if value not in (None, "")}
    for attempt in range(1, max_attempts + 1):
        if not remaining:
            break
        print(f"  [{platform}] danmaku retry {attempt}/{max_attempts}: {len(remaining)} drama(s)")
        next_failed: set[str] = set()
        for idx, drama_id in enumerate(sorted(remaining), 1):
            try:
                refresh_one(drama_id)
            except RuntimeError as exc:
                if "HTTP_418" in str(exc):
                    raise
                print(f"  [{platform}] retry {attempt}/{max_attempts} ERROR on {drama_id}: {exc}")
                next_failed.add(drama_id)
            except Exception as exc:
                print(f"  [{platform}] retry {attempt}/{max_attempts} ERROR on {drama_id}: {exc}")
                next_failed.add(drama_id)
            else:
                print(f"  [{platform}] retry {attempt}/{max_attempts} ({idx}/{len(remaining)}) drama {drama_id}: ok")
        remaining = next_failed
    if remaining:
        print(f"  [{platform}] WARN: danmaku still failed after {max_attempts} retries: {', '.join(sorted(remaining))}")
        if mark_failed is not None:
            for drama_id in sorted(remaining):
                mark_failed(drama_id)
    return remaining


def manbo_danmaku_count_too_low(
    previous_count: object,
    next_count: object,
    *,
    ratio: float = MANBO_DANMAKU_LOW_VALUE_RATIO,
) -> bool:
    try:
        previous = int(previous_count)
        current = int(next_count)
    except (TypeError, ValueError):
        return False
    if previous <= 0 or current < 0:
        return False
    return current < previous * (1 - ratio)


def assign_manbo_danmaku_uid_count(entry: dict, drama_id: str, uid_count: int) -> None:
    previous = entry.get("danmaku_uid_count")
    if manbo_danmaku_count_too_low(previous, uid_count):
        raise DanmakuRefreshError(
            f"low Manbo danmaku count for {drama_id}: previous={previous}, current={uid_count}, "
            f"threshold={MANBO_DANMAKU_LOW_VALUE_RATIO:.0%}"
        )
    entry["danmaku_uid_count"] = uid_count
    mark_metric_fetched(entry, "danmaku_uid_count")


def init_ranks_store() -> dict:
    return {
        "_meta": {"updated_at": now_iso()},
        "missevan": {"ranks": {}, "dramas": {}},
        "manbo": {"ranks": {}, "dramas": {}},
    }


def _rank_item_drama_id(item: object) -> str | None:
    if isinstance(item, dict):
        value = item.get("dramaId") or item.get("drama_id") or item.get("id")
    else:
        value = item
    if value in (None, ""):
        return None
    return str(value)


def collect_manbo_danmaku_target_ids(store: dict) -> set[str]:
    """Collect Manbo rank drama IDs whose paid danmaku UID counts should refresh."""
    targets: set[str] = set()
    ranks = store.get("manbo", {}).get("ranks") or {}
    for rank_key, rank in ranks.items():
        if rank_key == "peak":
            continue
        for item in rank.get("items") or []:
            drama_id = _rank_item_drama_id(item)
            if drama_id:
                targets.add(drama_id)
    return targets


def split_missevan_rank_danmaku_ids(
    ranks: object,
    *,
    rank_keys: set[str] | None = None,
) -> tuple[set[str], set[str]]:
    """Split Missevan standard-rank IDs into eligible and deferred danmaku sets."""
    eligible: set[str] = set()
    deferred: set[str] = set()
    if not isinstance(ranks, dict):
        return eligible, deferred

    for rank_key, (_type, _sub_type, _name, _fetch_limit, danmaku_limit) in MISSEVAN_RANKS.items():
        if rank_keys is not None and rank_key not in rank_keys:
            continue
        rank = ranks.get(rank_key)
        items = rank.get("items") if isinstance(rank, dict) else None
        if not isinstance(items, list):
            continue
        for position, item in enumerate(items, 1):
            destination = eligible if position <= danmaku_limit else deferred
            destination.update(_rank_item_drama_ids(item))
    return eligible, deferred


def extract_ongoing_ids(payload: object) -> set[str]:
    """Extract drama IDs from an ongoing payload."""
    if not isinstance(payload, dict):
        return set()
    records = payload.get("records")
    if not isinstance(records, dict):
        return set()
    ids: set[str] = set()
    for key, record in records.items():
        if not isinstance(record, dict):
            continue
        value = record.get("dramaId")
        if value in (None, ""):
            value = key
        if value not in (None, ""):
            ids.add(str(value))
    return ids


def load_ongoing_drama_ids(platform: str) -> set[str]:
    """Load ongoing drama IDs for one platform from Upstash."""
    key = ONGOING_KEYS[platform]
    return extract_ongoing_ids(_load_upstash_json(key)) - excluded_drama_ids(platform)


def merge_rank_and_ongoing_ids(rank_ids, ongoing_ids) -> set[str]:
    """Merge rank-selected and ongoing drama IDs, coercing values to strings."""
    merged: set[str] = set()
    for value in list(rank_ids or []) + list(ongoing_ids or []):
        if value not in (None, ""):
            merged.add(str(value))
    return merged


def _load_required_ongoing_payload(platform: str) -> dict:
    key = ONGOING_KEYS[platform]
    payload = _load_upstash_json_strict(key)
    if not isinstance(payload, dict) or not isinstance(payload.get("records"), dict):
        raise RuntimeError(f"Required ongoing data is missing or invalid: {key}")
    return payload


def collect_current_danmaku_scope_ids(platform: str, latest_payload: dict, ongoing_payload: dict) -> set[str]:
    """Build the current repair scope from the rank data already stored remotely."""
    platform_payload = latest_payload.get(platform)
    ranks = platform_payload.get("ranks") if isinstance(platform_payload, dict) else None
    if not isinstance(ranks, dict):
        raise RuntimeError(f"Required rank data is missing or invalid in ranks:latest for {platform}")

    if platform == "missevan":
        rank_keys = {
            key
            for key in MISSEVAN_RANKS
            if isinstance(ranks.get(key), dict) and isinstance(ranks[key].get("items"), list)
        }
        if not rank_keys:
            raise RuntimeError(f"Required Missevan standard rank data is missing from ranks:latest")
        eligible, _deferred = split_missevan_rank_danmaku_ids(ranks, rank_keys=rank_keys)
        scope = merge_rank_and_ongoing_ids(eligible, extract_ongoing_ids(ongoing_payload))
        dramas = platform_payload.get("dramas") or {}
        if isinstance(dramas, dict):
            scope.difference_update(
                str(drama_id)
                for drama_id, entry in dramas.items()
                if isinstance(entry, dict)
                and is_missevan_danmaku_not_required(entry.get("danmaku_uid_count"))
            )
        return scope - excluded_drama_ids(platform)

    if platform == "manbo":
        standard_rank_keys = {
            key
            for key in MANBO_RANKS
            if key != "peak"
            and isinstance(ranks.get(key), dict)
            and isinstance(ranks[key].get("items"), list)
        }
        if not standard_rank_keys:
            raise RuntimeError("Required Manbo standard rank data is missing from ranks:latest")
        return merge_rank_and_ongoing_ids(
            collect_manbo_danmaku_target_ids(latest_payload),
            extract_ongoing_ids(ongoing_payload),
        ) - excluded_drama_ids(platform)

    raise ValueError(f"Unsupported platform: {platform}")


def classify_missevan_danmaku_ids(
    rank_danmaku_ids: set[str],
    deferred_danmaku_ids: set[str],
    ongoing_ids: set[str],
) -> tuple[set[str], set[str]]:
    """Give top-30 and ongoing membership priority over positions 31-50."""
    eligible_ids = merge_rank_and_ongoing_ids(rank_danmaku_ids, ongoing_ids)
    deferred_ids = {
        str(value)
        for value in deferred_danmaku_ids
        if value not in (None, "") and str(value) not in eligible_ids
    }
    return eligible_ids, deferred_ids


# ---------------------------------------------------------------------------
# Phase 2: Fetch rank lists
# ---------------------------------------------------------------------------

def _seed_rank_only_entry(store: dict, platform: str, drama_id: str, source: dict) -> None:
    if not is_excluded_drama(platform, drama_id):
        return
    entry = store[platform].setdefault("dramas", {}).setdefault(drama_id, {})
    title = normalize(source.get("title") or source.get("name"))
    cover = source.get("coverPic") or source.get("largePic") or source.get("cover")
    if title:
        entry["name"] = title
    if cover:
        entry["cover"] = cover
    entry["maincvs"] = None


def fetch_missevan_ranks(
    requester: MissevanRequester,
    store: dict,
) -> tuple[set[str], set[str], set[str]]:
    """Return all, danmaku-eligible, and deferred Missevan rank drama IDs."""
    all_ids: set[str] = set()
    danmaku_ids: set[str] = set()
    deferred_danmaku_ids: set[str] = set()
    successful_rank_keys: set[str] = set()
    rank_items_for_danmaku: dict[str, dict[str, list[object]]] = {}
    ranks = store["missevan"].setdefault("ranks", {})

    # Standard ranks
    for key, (type_val, sub_type, name, fetch_limit, danmaku_limit) in MISSEVAN_RANKS.items():
        url = (
            "https://www.missevan.com/rank/details"
            f"?page_size={fetch_limit}&page=1&type={type_val}&sub_type={sub_type}"
        )
        print(f"  [missevan] fetching rank: {name} ...")
        try:
            data = requester.request_json(url)
        except Exception as exc:
            print(f"  [missevan] WARN: failed to fetch {name}: {exc}")
            continue
        info = data.get("info") or {}
        items_raw = (info.get("data") or [])[:fetch_limit]
        ranked_items = [
            (position, item)
            for position, item in enumerate(items_raw, 1)
            if isinstance(item, dict) and "id" in item
        ]
        items = []
        for position, source in ranked_items:
            drama_id = str(source["id"])
            row = {"dramaId": drama_id, "position": position}
            row.update({field: source[field] for field in
                        ("name", "title", "cover", "view_count", "hotValue", "diamondValue")
                        if field in source})
            items.append(row)
            _seed_rank_only_entry(store, "missevan", drama_id, source)
        ranks[key] = {"name": name, "fetched_at": now_iso(), "items": items}
        successful_rank_keys.add(key)
        rank_items_for_danmaku[key] = {"items": items_raw}
        all_ids.update(row["dramaId"] for row in items)
        print(f"  [missevan] {name}: {len(items)} items")

    danmaku_ids, deferred_danmaku_ids = split_missevan_rank_danmaku_ids(
        rank_items_for_danmaku,
        rank_keys=successful_rank_keys,
    )

    # Peak rank
    print("  [missevan] fetching rank: 巅峰榜 ...")
    try:
        data = requester.request_json("https://www.missevan.com/x/rank/peak-details")
        outer_data = data.get("data") or {}
        inner_list = outer_data.get("data") or []
        # Each inner_list item has "elements" array
        elements = []
        for group in inner_list:
            elements.extend(group.get("elements") or [])
        # Hardcoded overrides for peak dramaIds
        PEAK_DRAMAID_OVERRIDES: dict[str, list[str]] = {
            "二哈和他的白猫师尊广播剧（翼之声中文配音社团）": ["20741"],
            "娘娘腔（贾诩、苏莫离）": ["19255"],
            "错撩": ["52355"],
        }
        # Build series title -> dramaIds lookup for 猫耳 platform
        series_info = load_series_info()
        missevan_series: dict[str, list[str]] = {}
        for entry in series_info.values():
            if entry.get("platform") == "猫耳":
                missevan_series[entry.get("series title", "")] = entry.get("dramaIds", [])
        missevan_series.update(PEAK_DRAMAID_OVERRIDES)
        # Collect names not matched in drama-series-info
        unmatched_names: set[str] = set()
        for el in elements:
            name = el.get("name", "")
            if name and name not in missevan_series:
                unmatched_names.add(name)
        # Fallback: search authoritative Upstash v2 info for unmatched names.
        upstash_series: dict[str, list[str]] = {}
        if unmatched_names:
            print(f"  [missevan] 巅峰榜: {len(unmatched_names)} names not in drama-series-info, searching upstash ...")
            missevan_info = _load_upstash_json("missevan:info:v2") or {}
            for drama_id, node in missevan_info.items():
                title = node.get("title", "")
                if title in unmatched_names:
                    upstash_series.setdefault(title, []).append(str(drama_id))
        peak_items = []
        for position, el in enumerate(elements, 1):
            name = el.get("name", "")
            cvs = [cv.get("name", "") for cv in (el.get("cvs") or []) if cv.get("name")]
            drama_ids = missevan_series.get(name) or upstash_series.get(name, [])
            peak_items.append({
                "position": position,
                "name": name,
                "view_count": el.get("view_count"),
                "cover": el.get("cover", ""),
                "cvs": cvs,
                "dramaIds": drama_ids,
            })
        ranks["peak"] = {"name": "巅峰榜", "fetched_at": now_iso(), "items": peak_items}
        print(f"  [missevan] 巅峰榜: {len(peak_items)} items")
    except Exception as exc:
        print(f"  [missevan] WARN: failed to fetch 巅峰榜: {exc}")

    return all_ids, danmaku_ids, deferred_danmaku_ids


def fetch_manbo_ranks(store: dict) -> set[str]:
    """Fetch all Manbo rank lists, updating store. Return set of drama IDs."""
    all_ids: set[str] = set()
    ranks = store["manbo"].setdefault("ranks", {})

    for key, (rank_id, name, limit, value_field) in MANBO_RANKS.items():
        url = f"https://api.kilamanbo.com/api/v530/rank/drama/common/detail?rankId={rank_id}"
        print(f"  [manbo] fetching rank: {name} ...")
        try:
            data = request_manbo_json(url)
        except Exception as exc:
            print(f"  [manbo] WARN: failed to fetch {name}: {exc}")
            continue
        body = data.get("b") or data.get("data") or {}
        drama_list = body.get("radioDramaRespList") or []
        if limit is not None:
            drama_list = drama_list[:limit]
        unit_name = body.get("unitName", "")
        items = []
        for position, d in enumerate(drama_list, 1):
            drama_id = str(d.get("radioDramaIdStr") or d.get("radioDramaId", ""))
            val = d.get(value_field, 0)
            if drama_id:
                items.append({"dramaId": drama_id, "position": position, value_field: val})
                all_ids.add(drama_id)
                _seed_rank_only_entry(store, "manbo", drama_id, d)
        ranks[key] = {"name": name, "rankId": rank_id, "unitName": unit_name, "fetched_at": now_iso(), "items": items}
        print(f"  [manbo] {name}: {len(items)} items")

    return all_ids


# ---------------------------------------------------------------------------
# Phase 4: Missevan drama detail collection
# ---------------------------------------------------------------------------

def _load_missevan_active_library() -> dict:
    payload = _load_upstash_json("missevan:info:v2")
    return payload if isinstance(payload, dict) else {}


def _saved_missevan_paid_sound_ids(drama_id: str, load_library: Callable[[], dict]) -> list[str] | None:
    node = load_library().get(drama_id)
    values = node.get("paidSoundIds") if isinstance(node, dict) else None
    if not isinstance(values, list):
        return None
    sound_ids = [missevan_sound_id(value) for value in values]
    if not all(sound_ids):
        return None
    return list(dict.fromkeys(sound_ids))


def _is_missevan_http_403(exc: Exception) -> bool:
    return isinstance(exc, requests.HTTPError) and exc.response is not None and exc.response.status_code == 403


def fetch_missevan_drama_details(
    requester: MissevanRequester,
    drama_ids: set[str],
    store: dict,
    *,
    skip_danmaku: bool,
    danmaku_ids: set[str] | None = None,
    pending_ids: set[str] | None = None,
    danmaku_retry_ids: set[str] | None = None,
) -> None:
    """Fetch detailed info for each Missevan drama ID."""
    dramas = store["missevan"].setdefault("dramas", {})
    failed_danmaku_ids = danmaku_retry_ids if danmaku_retry_ids is not None else set()
    detail_ids = drama_ids - failed_danmaku_ids
    total = len(detail_ids)
    rejected_ids: set[str] = set()

    active_library = cache(_load_missevan_active_library)

    def fallback_view_count(drama_id: str, reason: str) -> int | None:
        node = active_library().get(drama_id)
        if not isinstance(node, dict):
            return None
        return fetch_missevan_fallback_view_count(requester, drama_id, node, reason=reason)

    for idx, drama_id in enumerate(sorted(detail_ids), 1):
        print(f"  [missevan] ({idx}/{total}) drama {drama_id} ...")
        entry: dict = dramas.get(str(drama_id), {})
        should_skip_dm = skip_danmaku or (danmaku_ids is not None and str(drama_id) not in danmaku_ids)
        try:
            _fetch_one_missevan(
                requester,
                str(drama_id),
                entry,
                skip_danmaku=should_skip_dm,
                clear_danmaku_on_skip=skip_danmaku,
                fallback_view_count=fallback_view_count,
                load_library=active_library,
            )
        except RejectedDramaRecord as exc:
            if is_excluded_drama("missevan", drama_id) and not is_rank_excluded_drama("missevan", drama_id):
                if pending_ids is not None:
                    pending_ids.discard(str(drama_id))
                print(f"  [missevan] rank-only entry retained {drama_id}: {exc}")
                continue
            rejected_ids.add(str(drama_id))
            dramas.pop(str(drama_id), None)
            remove_drama_ids_from_rank_items(store, "missevan", {str(drama_id)})
            if pending_ids is not None:
                pending_ids.discard(str(drama_id))
            print(f"  [missevan] rejected {drama_id}: {exc}")
            save_json(RANKS_PATH, store)
            continue
        except RuntimeError as exc:
            if isinstance(exc, DanmakuRefreshError):
                failed_danmaku_ids.add(str(drama_id))
            if "HTTP_418" in str(exc):
                print(f"  [missevan] FATAL: rate limited (418). Saving progress and stopping.")
                dramas[str(drama_id)] = entry
                save_json(RANKS_PATH, store)
                raise
            print(f"  [missevan] ERROR on {drama_id}: {exc}")
        except Exception as exc:
            print(f"  [missevan] ERROR on {drama_id}: {exc}")
        else:
            if pending_ids is not None:
                pending_ids.discard(str(drama_id))
        dramas[str(drama_id)] = entry
        save_json(RANKS_PATH, store)

    def retry_one_danmaku(drama_id: str) -> None:
        entry = dramas.get(str(drama_id), {})
        try:
            _refresh_missevan_danmaku(requester, drama_id, entry, daily_retry=True, load_library=active_library)
            entry["fetched_at"] = now_iso()
            failed_danmaku_ids.discard(drama_id)
            if pending_ids is not None:
                pending_ids.discard(str(drama_id))
        finally:
            dramas[str(drama_id)] = entry
            save_json(RANKS_PATH, store)

    def mark_danmaku_failed(drama_id: str) -> None:
        entry = dramas.get(str(drama_id), {})
        record_unavailable_danmaku_count(entry, keep_not_required=False)
        dramas[str(drama_id)] = entry
        save_json(RANKS_PATH, store)

    retry_failed_danmaku_ids(
        "missevan",
        failed_danmaku_ids,
        retry_one_danmaku,
        mark_failed=mark_danmaku_failed,
    )
    remove_drama_ids_from_rank_items(store, "missevan", rejected_ids)


def _check_missevan_rank_catalog(drama_id: str, catalog: object) -> None:
    rank_only = is_excluded_drama("missevan", drama_id) and not is_rank_excluded_drama("missevan", drama_id)
    if not is_target_catalog("missevan", catalog) and not rank_only:
        raise RejectedDramaRecord(f"non-target catalog={catalog}")


def _fetch_one_missevan(
    requester: MissevanRequester,
    drama_id: str,
    entry: dict,
    *,
    skip_danmaku: bool,
    clear_danmaku_on_skip: bool,
    fallback_view_count: Callable[[str, str], int | None] | None = None,
    load_library: Callable[[], dict] = _load_missevan_active_library,
) -> None:
    # Basic drama info
    url = f"https://www.missevan.com/dramaapi/getdrama?drama_id={drama_id}"
    try:
        data = requester.request_json(url)
        info = data.get("info") if isinstance(data, dict) else None
        drama = info.get("drama") if isinstance(info, dict) else None
        if not isinstance(drama, dict):
            raise RuntimeError("missing drama detail")
        title = normalize(drama.get("name"))
        if not title:
            raise RejectedDramaRecord("empty title")
    except (requests.RequestException, RuntimeError, ValueError) as exc:
        if "HTTP_418" in str(exc):
            raise
        saved_paid_sounds = None
        if not skip_danmaku and _is_missevan_http_403(exc):
            saved_paid_sounds = _saved_missevan_paid_sound_ids(drama_id, load_library)
        count = fallback_view_count(drama_id, str(exc)) if fallback_view_count is not None else None
        if count is None and saved_paid_sounds is None:
            raise
        if count is not None:
            assign_fetched_metric(entry, "view_count", count)
        if saved_paid_sounds is not None:
            print(f"    [danmaku] drama {drama_id}: HTTP 403; using paidSoundIds from Upstash")
            _fetch_missevan_danmaku_by_sound_ids(saved_paid_sounds, entry, drama_id=drama_id)
            entry["fetched_at"] = now_iso()
            return
        record_unknown_paid_episode_count(entry)
        if not skip_danmaku:
            record_unavailable_danmaku_count(entry, keep_not_required=False)
        elif clear_danmaku_on_skip:
            entry["danmaku_uid_count"] = None
        else:
            entry.setdefault("danmaku_uid_count", None)
        return
    _check_missevan_rank_catalog(drama_id, drama.get("catalog"))
    episodes_section = info.get("episodes")
    episode_rows = episodes_section.get("episode") if isinstance(episodes_section, dict) else None
    if not isinstance(episode_rows, list):
        episode_rows = None
    count = missevan_view_count(drama)
    if count is None and fallback_view_count is not None:
        fallback_count = fallback_view_count(drama_id, "getdrama 未返回有效播放量")
    else:
        fallback_count = None
    paid_count = _missevan_paid_episode_count(episode_rows) if episode_rows is not None else None
    if paid_count is not None:
        assign_fetched_metric(entry, "PaidEpisodesCount", paid_count)
    elif count is not None or fallback_view_count is not None or episode_rows is not None:
        record_unknown_paid_episode_count(entry)

    entry["name"] = title
    entry["cover"] = drama.get("cover", entry.get("cover", ""))
    assign_fetched_metric(entry, "view_count", count if fallback_count is None else fallback_count)

    # Reward detail
    try:
        reward_url = f"https://www.missevan.com/reward/drama-reward-detail?drama_id={drama_id}"
        reward_data = requester.request_json(reward_url)
        reward_info = reward_data.get("info") or {}
        reward_detail = reward_info.get("data")
        reward_num = reward_info.get("reward_num")
        if reward_num is None and isinstance(reward_detail, dict):
            reward_num = reward_detail.get("reward_num")
        assign_fetched_metric(entry, "reward_num", int(reward_num) if reward_num is not None else None)
    except Exception:
        entry.setdefault("reward_num", 0)

    # Reward total (coin sum)
    try:
        rank_url = f"https://www.missevan.com/reward/user-reward-rank?period=3&drama_id={drama_id}"
        rank_data = requester.request_json(rank_url)
        rank_info = rank_data.get("info") or {}
        rank_list = rank_info.get("list")
        if rank_list is None:
            rank_list = rank_info.get("data")
        if isinstance(rank_list, dict):
            rank_list = rank_list.get("list")
        reward_total = sum(int(item.get("coin") or 0) for item in rank_list) if isinstance(rank_list, list) else None
        assign_fetched_metric(entry, "reward_total", reward_total)
    except Exception:
        entry.setdefault("reward_total", 0)

    # updated_at + subscription_num via getdramabysound
    sound_ids = (
        missevan_sound_id(ep.get("sound_id")) for ep in episode_rows or [] if isinstance(ep, dict)
    )
    first_sound_id = next((sound_id for sound_id in sound_ids if sound_id), "")
    if first_sound_id:
        try:
            sound_url = f"https://www.missevan.com/dramaapi/getdramabysound?sound_id={first_sound_id}"
            sound_data = requester.request_json(sound_url)
            sound_drama = (sound_data.get("info") or {}).get("drama") or {}
            assign_fetched_metric(entry, "subscription_num", sound_drama.get("subscription_num"))
            lastupdate = sound_drama.get("lastupdate_time")
            if lastupdate:
                if isinstance(lastupdate, (int, float)):
                    entry["updated_at"] = datetime.fromtimestamp(lastupdate, tz=timezone.utc).isoformat()
                else:
                    entry["updated_at"] = str(lastupdate)
            else:
                entry.setdefault("updated_at", None)
        except Exception:
            entry.setdefault("subscription_num", 0)
            entry.setdefault("updated_at", None)
    else:
        entry.setdefault("subscription_num", 0)
        entry["updated_at"] = None

    # Danmaku UID count
    if skip_danmaku:
        if clear_danmaku_on_skip:
            entry["danmaku_uid_count"] = None
        else:
            entry.setdefault("danmaku_uid_count", None)
    elif paid_count is None:
        record_unavailable_danmaku_count(entry, keep_not_required=False)
    else:
        _fetch_missevan_danmaku(requester, episode_rows, entry, drama_id=drama_id, preserve_paid_timestamp=True)

    entry["fetched_at"] = now_iso()


def _missevan_paid_episode_count(episodes: list) -> int | None:
    paid_sounds = missevan_paid_sound_ids(episodes)
    return None if paid_sounds is None else len(paid_sounds)


def _fetch_missevan_danmaku(requester: MissevanRequester, episodes: list[dict] | None, entry: dict,
                           *, drama_id: str = "", preserve_paid_timestamp: bool = False) -> None:
    """Fetch danmaku for paid episodes and count unique UIDs."""
    paid_sounds = missevan_paid_sound_ids(episodes)
    if paid_sounds is None:
        if entry.get("PaidEpisodesCount") is None:
            record_unknown_paid_episode_count(entry)
        record_unavailable_danmaku_count(entry)
        raise DanmakuRefreshError(f"Missevan drama {drama_id}: missing episode list or unknown episode payment status")
    titles = {missevan_sound_id(ep.get("sound_id")): ep.get("name") or ep.get("soundstr") or "" for ep in episodes or []}
    _fetch_missevan_danmaku_by_sound_ids(
        paid_sounds, entry, drama_id=drama_id, titles=titles, preserve_paid_timestamp=preserve_paid_timestamp,
    )


def _fetch_missevan_danmaku_by_sound_ids(
    paid_sounds: list[str], entry: dict, *, drama_id: str, titles: dict | None = None,
    preserve_paid_timestamp: bool = False,
) -> None:
    paid_count = len(paid_sounds)
    markers = entry.get("_metric_fetched_at")
    confirmed_count = isinstance(markers, dict) and markers.get("PaidEpisodesCount")
    if not preserve_paid_timestamp or not confirmed_count or entry.get("PaidEpisodesCount") != paid_count:
        assign_fetched_metric(entry, "PaidEpisodesCount", paid_count)
    if not paid_sounds:
        entry["danmaku_uid_count"] = 0
        mark_metric_fetched(entry, "danmaku_uid_count")
        print("    [danmaku] paid_sounds=0 success=0 failed=0 unique_users=0")
        return

    uid_set: set[str] = set()
    failed_sounds: list[str] = []
    success_sounds = 0
    titles = titles or {}
    for sound_id in paid_sounds:
        fetched_count = None
        complete = False
        try:
            dm_url = f"https://www.missevan.com/sound/getdm?soundid={sound_id}"
            resp = requests.get(dm_url, headers=MISSEVAN_HEADERS, timeout=30)
            resp.raise_for_status()
            if DANMAKU_DETAIL_LOG is not None:
                fetched_count = _parse_missevan_dm_xml_with_count(resp.text, uid_set)
            else:
                _parse_missevan_dm_xml(resp.text, uid_set)
            success_sounds += 1
            complete = True
        except requests.HTTPError as exc:
            response = getattr(exc, "response", None)
            status_code = getattr(response, "status_code", None)
            if status_code == 418:
                raise DanmakuRefreshError(f"HTTP_418 while fetching Missevan danmaku sound {sound_id}") from exc
            print(f"    [danmaku] WARN: failed for sound {sound_id}: {exc}")
            failed_sounds.append(sound_id)
        except Exception as exc:
            print(f"    [danmaku] WARN: failed for sound {sound_id}: {exc}")
            failed_sounds.append(sound_id)
        finally:
            record_episode_detail("missevan", drama_id, sound_id, titles.get(sound_id, ""), fetched_count, complete)
        time.sleep(0.35)  # small delay per episode
    print(
        f"    [danmaku] paid_sounds={len(paid_sounds)} success={success_sounds} "
        f"failed={len(failed_sounds)} unique_users={len(uid_set)}"
    )
    if failed_sounds:
        raise DanmakuRefreshError(f"failed Missevan danmaku sounds: {', '.join(failed_sounds)}")
    entry["danmaku_uid_count"] = len(uid_set)
    mark_metric_fetched(entry, "danmaku_uid_count")


def _parse_missevan_dm_xml(xml_text: str, uid_set: set[str]) -> None:
    """Parse Missevan danmaku XML, extracting unique UIDs (position 6 in p attr)."""
    for match in re.finditer(r'<d p="([^"]+)"', xml_text):
        parts = match.group(1).split(",")
        if len(parts) > 6 and parts[6]:
            uid_set.add(parts[6])


def _parse_missevan_dm_xml_with_count(xml_text: str, uid_set: set[str]) -> int:
    """Count XML entries and collect legacy raw UIDs without building a tree."""
    # Comments, CDATA, DTDs and processing instructions can contain text matched
    # by the legacy UID regex. A normal XML declaration still uses the fast path.
    # Preserve those uncommon payloads exactly rather than interpreting them anew.
    if "<!" in xml_text or re.search(r'<\?(?!xml(?:\s|\?>))', xml_text):
        root = ET.fromstring(xml_text)
        if root.tag not in ("i", "d"):
            raise ValueError("invalid Missevan danmaku XML root")
        count = sum(1 for _ in root.iter("d"))
        _parse_missevan_dm_xml(xml_text, uid_set)
        return count

    xml_bytes = xml_text.encode("utf-8")
    parser = expat.ParserCreate(encoding="utf-8", namespace_separator="}")
    raw_uid_pattern = re.compile(rb'<d p="([^"]+)"')
    episode_uids: set[str] = set()
    count = 0
    root_seen = False

    def start_element(name: str, _attributes: dict[str, str]) -> None:
        nonlocal count, root_seen
        if not root_seen:
            if name not in ("i", "d"):
                raise ValueError("invalid Missevan danmaku XML root")
            root_seen = True
        if name == "d":
            count += 1
        # Use the original bytes: XML attribute decoding, quote styles and
        # attribute ordering must not change the existing UID deduplication.
        match = raw_uid_pattern.match(xml_bytes, parser.CurrentByteIndex)
        if match is not None:
            parts = match[1].decode("utf-8").split(",")
            if len(parts) > 6 and parts[6]:
                episode_uids.add(parts[6])

    parser.StartElementHandler = start_element
    try:
        parser.Parse(xml_bytes, True)
    finally:
        parser.StartElementHandler = None  # Break the parser/callback reference cycle.
    # The old path validated the entire XML before adding any episode UIDs.
    uid_set.update(episode_uids)
    return count


# ---------------------------------------------------------------------------
# Phase 5: Manbo drama detail collection
# ---------------------------------------------------------------------------

def fetch_manbo_drama_details(
    drama_ids: set[str],
    store: dict,
    *,
    skip_danmaku: bool,
    danmaku_ids: set[str] | None = None,
    pending_ids: set[str] | None = None,
) -> None:
    """Fetch detailed info for each Manbo drama ID."""
    dramas = store["manbo"].setdefault("dramas", {})
    total = len(drama_ids)
    save_counter = 0
    failed_danmaku_ids: set[str] = set()
    danmaku_progress: dict[str, dict] = {}
    rejected_ids: set[str] = set()
    for idx, drama_id in enumerate(sorted(drama_ids), 1):
        print(f"  [manbo] ({idx}/{total}) drama {drama_id} ...")
        entry: dict = dramas.get(drama_id, {})
        try:
            _fetch_one_manbo(drama_id, entry)
        except RejectedDramaRecord as exc:
            if is_excluded_drama("manbo", drama_id) and not is_rank_excluded_drama("manbo", drama_id):
                # Library rejection must not remove an official rank entry.
                if pending_ids is not None:
                    pending_ids.discard(str(drama_id))
                print(f"  [manbo] rank-only entry retained {drama_id}: {exc}")
                save_counter += 1
                continue
            rejected_ids.add(str(drama_id))
            dramas.pop(str(drama_id), None)
            if pending_ids is not None:
                pending_ids.discard(str(drama_id))
            print(f"  [manbo] rejected {drama_id}: {exc}")
            save_counter += 1
            continue
        except Exception as exc:
            print(f"  [manbo] ERROR on {drama_id}: {exc}")
            entry.pop("danmaku_paid_episode_count", None)
            dramas[drama_id] = entry
            save_counter += 1
            if save_counter >= 5:
                save_json(RANKS_PATH, store)
                save_counter = 0
            continue

        if skip_danmaku:
            entry["danmaku_uid_count"] = None
        elif danmaku_ids is None or drama_id in danmaku_ids:
            try:
                _, uid_count = fetch_one_manbo_danmaku_count(
                    drama_id, progress=danmaku_progress.setdefault(str(drama_id), {}), entry=entry
                )
                assign_manbo_danmaku_uid_count(entry, drama_id, uid_count)
            except Exception as exc:
                print(f"  [manbo] DANMAKU ERROR on {drama_id}: {exc}")
                failed_danmaku_ids.add(str(drama_id))
        entry.pop("danmaku_paid_episode_count", None)
        dramas[drama_id] = entry
        if pending_ids is not None and str(drama_id) not in failed_danmaku_ids:
            pending_ids.discard(str(drama_id))
        save_counter += 1
        if save_counter >= 5:
            save_json(RANKS_PATH, store)
            save_counter = 0
    if save_counter > 0:
        save_json(RANKS_PATH, store)

    def retry_one_danmaku(drama_id: str) -> None:
        entry = dramas.get(str(drama_id), {})
        _, uid_count = fetch_one_manbo_danmaku_count(
            str(drama_id), progress=danmaku_progress.setdefault(str(drama_id), {}), entry=entry
        )
        assign_manbo_danmaku_uid_count(entry, str(drama_id), uid_count)
        entry["fetched_at"] = now_iso()
        entry.pop("danmaku_paid_episode_count", None)
        dramas[str(drama_id)] = entry
        if pending_ids is not None:
            pending_ids.discard(str(drama_id))
        save_json(RANKS_PATH, store)

    def mark_danmaku_failed(drama_id: str) -> None:
        entry = dramas.get(str(drama_id), {})
        record_unavailable_danmaku_count(entry)
        entry.pop("danmaku_paid_episode_count", None)
        dramas[str(drama_id)] = entry
        save_json(RANKS_PATH, store)

    retry_failed_danmaku_ids(
        "manbo",
        failed_danmaku_ids,
        retry_one_danmaku,
        mark_failed=mark_danmaku_failed,
    )
    remove_drama_ids_from_rank_items(store, "manbo", rejected_ids)


def _fetch_one_manbo(drama_id: str, entry: dict) -> None:
    url = f"https://api.kilamanbo.com/api/v530/radio/drama/detail?radioDramaId={drama_id}"
    data = request_manbo_json(url)
    body = data.get("b") or data.get("data") or {}

    title = normalize(body.get("title"))
    catalog = body.get("catelog")
    if catalog is None:
        catalog = body.get("category")
    if not title:
        raise RejectedDramaRecord("empty title")
    rank_only = is_excluded_drama("manbo", drama_id) and not is_rank_excluded_drama("manbo", drama_id)
    if not is_target_catalog("manbo", catalog) and not rank_only:
        raise RejectedDramaRecord(f"non-target catalog={catalog}")

    paid_sets = _manbo_paid_sets_by_id(body)
    if paid_sets is not None:
        assign_fetched_metric(entry, "PaidEpisodesCount", len(paid_sets))
    elif body.get("watchCount") is not None:
        record_unknown_paid_episode_count(entry)

    entry["name"] = title
    entry["cover"] = body.get("coverPic") or body.get("largePic") or body.get("cover", entry.get("cover", ""))
    assign_fetched_metric(entry, "view_count", body.get("watchCount"))
    assign_fetched_metric(entry, "favorite_count", body.get("favoriteCount"))

    # isVIP: whether the drama is a VIP (member) drama
    vip_free = int(body.get("vipFree") or 0)
    entry["isVIP"] = vip_free == 1

    # pay_count: use memberListenCount for member dramas, payCount otherwise
    assign_fetched_metric(entry, "pay_count", body.get("memberListenCount" if vip_free == 1 else "payCount"))

    # diamond_value: from v530 radioDramaRankResp.totalDiamond
    rank_resp = body.get("radioDramaRankResp") or {}
    assign_fetched_metric(entry, "diamond_value", rank_resp.get("totalDiamond"))

    # updated_at
    update_time = body.get("updateTime")
    if update_time:
        if isinstance(update_time, (int, float)):
            entry["updated_at"] = datetime.fromtimestamp(update_time / 1000, tz=timezone.utc).isoformat()
        else:
            entry["updated_at"] = str(update_time)
    else:
        entry["updated_at"] = None

    entry["fetched_at"] = now_iso()


def _manbo_episode_payment_status(episode: dict) -> bool | None:
    known_statuses: list[bool] = []
    for field in ("payType", "setPayType", "vipFree"):
        value = episode.get(field)
        if value in (None, ""):
            continue
        if type(value) not in (bool, int, str) or value not in (0, 1, "0", "1"):
            return None
        known_statuses.append(value in (1, "1"))
    for field in ("price", "memberPrice", "member_price"):
        value = episode.get(field)
        if value in (None, ""):
            continue
        if is_numeric_drama_id(value):
            known_statuses.append(int(value) > 0)
        elif type(value) is float and 0 <= value < float("inf"):
            known_statuses.append(value > 0)
        else:
            return None
    return any(known_statuses) if known_statuses else None


def _extract_manbo_set_id(episode: dict) -> str | None:
    for key in (
        "radioDramaSetIdStr",
        "radioDramaSetId",
        "dramaSetIdStr",
        "dramaSetId",
        "setId",
        "sound_id",
        "id",
    ):
        value = episode.get(key)
        if type(value) in (str, int) and str(value).strip():
            return str(value).strip()
    return None


def _extract_manbo_set_list(payload: dict) -> list[object]:
    for key in MANBO_SET_LIST_FIELDS:
        value = payload.get(key)
        if isinstance(value, list):
            return value
    return []


def _manbo_paid_sets_by_id(payload: dict) -> dict[str, dict] | None:
    if not manbo_set_list_is_known(payload):
        return None
    paid_sets: dict[str, dict] = {}
    for episode in _extract_manbo_set_list(payload):
        if not isinstance(episode, dict):
            return None
        set_id = _extract_manbo_set_id(episode)
        is_paid = _manbo_episode_payment_status(episode)
        if set_id is None or is_paid is None:
            return None
        if is_paid:
            paid_sets[set_id] = episode
    return paid_sets


def fetch_manbo_paid_set_ids(
    drama_id: str,
    *,
    request_json=request_manbo_json,
    episode_titles: dict[str, str] | None = None,
) -> list[str]:
    """Return paid set IDs; require a set list or an explicit zero online count."""
    detail_requests = [
        lambda: request_manbo_web_json(
            f"/web_manbo/dramaDetail?dramaId={drama_id}",
            request_json=request_json,
        ),
        lambda: request_json(
            f"https://api.kilamanbo.com/api/v530/radio/drama/detail?radioDramaId={drama_id}"
        ),
    ]
    last_error: Exception | None = None
    for load_detail in detail_requests:
        try:
            data = load_detail()
        except Exception as exc:
            last_error = exc
            continue
        payload = data.get("data") or data.get("b") or {}
        if not isinstance(payload, dict) or not manbo_set_list_is_known(payload):
            last_error = RuntimeError(
                "invalid Manbo drama detail response: expected a supported set list field"
            )
            continue
        paid_sets = _manbo_paid_sets_by_id(payload)
        if paid_sets is None:
            last_error = RuntimeError("invalid Manbo drama detail response: cannot classify all episodes by set ID and payment status")
            continue
        if episode_titles is not None:
            for set_id, episode in paid_sets.items():
                episode_titles[set_id] = str(episode.get("setTitle") or episode.get("setName") or episode.get("name") or "")
        return list(paid_sets)
    if last_error is not None:
        raise last_error
    raise RuntimeError("Manbo drama detail unavailable: no supported set list")


def _request_manbo_danmaku_page(
    set_id: str,
    page_no: int,
    *,
    request_json=request_manbo_json,
    page_size: int = MANBO_DANMAKU_PAGE_SIZE,
    retry_delay: float = 0.5,
    short_page_retries: int = MANBO_DANMAKU_SHORT_PAGE_RETRIES,
    short_page_retry_delay: float = MANBO_DANMAKU_SHORT_PAGE_RETRY_DELAY,
    expected_total_count: int | None = None,
) -> dict:
    path = (
        "/web_manbo/getDanmaKuPgList"
        f"?pageSize={page_size}&dramaSetId={set_id}&pageNo={page_no}"
    )
    last_error: Exception | None = None
    max_short_attempts = max(1, short_page_retries)
    for short_attempt in range(1, max_short_attempts + 1):
        data = None
        for attempt in range(1, MANBO_DANMAKU_REQUEST_RETRIES + 1):
            try:
                data = request_manbo_web_json(path, request_json=request_json)
                break
            except Exception as exc:
                last_error = exc
                if attempt >= MANBO_DANMAKU_REQUEST_RETRIES:
                    raise
                time.sleep(retry_delay * attempt)
        if data is None:
            raise last_error or RuntimeError("failed to fetch Manbo danmaku page")

        total_count, _total_pages, _users, entry_count = _extract_manbo_danmaku_page(data, page_size=page_size)
        expected_count = total_count if expected_total_count is None else expected_total_count
        expected_entries = expected_manbo_danmaku_page_entries(expected_count, page_no, page_size)
        if entry_count >= expected_entries or short_attempt >= max_short_attempts:
            return data
        time.sleep(short_page_retry_delay * short_attempt)

    raise last_error or RuntimeError("failed to fetch Manbo danmaku page")


def expected_manbo_danmaku_page_entries(total_count: int, page_no: int, page_size: int) -> int:
    remaining = max(0, total_count - max(0, page_no - 1) * page_size)
    return min(page_size, remaining)


def _extract_manbo_danmaku_page(data: dict, *, page_size: int) -> tuple[int, int, set[str], int]:
    payload = data.get("data") or {}
    entries = payload.get("list") if isinstance(payload, dict) else []
    users = {
        str(item.get("eid"))
        for item in (entries or [])
        if isinstance(item, dict) and item.get("eid") not in (None, "")
    }
    total_count = safe_int(payload.get("count") if isinstance(payload, dict) else 0, len(users))
    total_pages = max(1, (total_count + page_size - 1) // page_size)
    entry_count = len(entries or []) if isinstance(entries, list) else 0
    return total_count, total_pages, users, entry_count


def fetch_manbo_paid_danmaku_benchmark(
    drama_id: str,
    *,
    title: str = "",
    request_json=request_manbo_json,
    paid_set_id_loader=fetch_manbo_paid_set_ids,
    page_size: int = MANBO_DANMAKU_PAGE_SIZE,
    page_concurrency: int = MANBO_DANMAKU_PAGE_CONCURRENCY,
    retry_delay: float = 0.5,
    short_page_retries: int = MANBO_DANMAKU_SHORT_PAGE_RETRIES,
    short_page_retry_delay: float = MANBO_DANMAKU_SHORT_PAGE_RETRY_DELAY,
    progress: dict | None = None,
) -> dict:
    """Fetch missing/incomplete pages, retaining complete pages in caller-owned progress."""
    started = time.perf_counter()
    state = progress if progress is not None else {}
    identity = (str(drama_id), page_size)
    if state and state.get("identity") != identity:
        raise ValueError("Manbo danmaku progress belongs to another drama or page size")
    if not state:
        episode_titles: dict[str, str] = {}
        if DANMAKU_DETAIL_LOG is not None and paid_set_id_loader is fetch_manbo_paid_set_ids:
            paid_set_ids = paid_set_id_loader(drama_id, request_json=request_json, episode_titles=episode_titles)
        else:
            paid_set_ids = paid_set_id_loader(drama_id, request_json=request_json)
        state.update(
            identity=identity,
            paid_set_ids=paid_set_ids,
            users=set(),
            complete_pages={},
            partial_pages={},
            totals={},
            episode_titles=episode_titles,
        )
    paid_set_ids = state["paid_set_ids"]
    complete_pages = state["complete_pages"]
    partial_pages = state["partial_pages"]
    total_danmaku_by_set = state["totals"]
    failed_pages: list[dict[str, object]] = []
    attempted_sets: set[str] = set()

    def fetch_and_extract(
        set_id: str,
        page_no: int,
        expected_total_count: int | None = None,
    ) -> tuple[str, int, int, int, set[str], int, int]:
        data = _request_manbo_danmaku_page(
            set_id,
            page_no,
            request_json=request_json,
            page_size=page_size,
            retry_delay=retry_delay,
            short_page_retries=short_page_retries,
            short_page_retry_delay=short_page_retry_delay,
            expected_total_count=expected_total_count,
        )
        total_count, total_pages, page_users, entry_count = _extract_manbo_danmaku_page(data, page_size=page_size)
        expected_count = total_count if expected_total_count is None else expected_total_count
        expected_entries = expected_manbo_danmaku_page_entries(expected_count, page_no, page_size)
        return set_id, page_no, total_count, total_pages, page_users, entry_count, expected_entries

    def fetch_pages(pages: list[tuple[str, int]]) -> None:
        attempted_sets.update(set_id for set_id, _page_no in pages)
        workers = max(1, min(page_concurrency, len(pages) or 1))
        with ThreadPoolExecutor(max_workers=workers) as executor:
            future_to_page = {
                executor.submit(fetch_and_extract, set_id, page_no, total_danmaku_by_set.get(set_id)): (set_id, page_no)
                for set_id, page_no in pages
            }
            for future in as_completed(future_to_page):
                set_id, page_no = future_to_page[future]
                key = (set_id, page_no)
                try:
                    result = future.result()
                except Exception as exc:
                    failed_pages.append({"set_id": set_id, "page_no": page_no, "error": str(exc)})
                    continue
                _, _, total_count, _, page_users, entry_count, expected_entries = result
                # Freeze each set's first observed count across retries, even if
                # later responses report a lower count alongside a short page.
                total_danmaku_by_set.setdefault(set_id, total_count)
                if entry_count < expected_entries:
                    partial_pages[key] = (page_users, entry_count)
                    failed_pages.append({
                        "set_id": set_id,
                        "page_no": page_no,
                        "expected_entries": expected_entries,
                        "actual_entries": entry_count,
                        "error": (
                            "incomplete Manbo danmaku page: "
                            f"page={page_no}, entries={entry_count}/{expected_entries}"
                        ),
                    })
                else:
                    complete_pages[key] = entry_count
                    state["users"].update(page_users)
                    partial_pages.pop(key, None)

    fetch_pages([(set_id, 1) for set_id in paid_set_ids if (set_id, 1) not in complete_pages])
    total_pages_by_set = {
        set_id: max(1, (total_count + page_size - 1) // page_size)
        for set_id, total_count in total_danmaku_by_set.items()
    }

    remaining_pages = [
        (set_id, page_no)
        for set_id, total_pages in total_pages_by_set.items()
        for page_no in range(2, total_pages + 1)
        if (set_id, page_no) not in complete_pages
    ]
    fetch_pages(remaining_pages)

    # Summaries include the latest partial response for diagnostics. Only full
    # pages are retained as successful; a replacement never double counts UIDs.
    users = state["users"].copy()
    page_counts = dict(complete_pages)
    for key, (page_users, entry_count) in partial_pages.items():
        users.update(page_users)
        page_counts[key] = entry_count
    fetched_pages_by_set: dict[str, int] = {}
    fetched_danmaku_by_set: dict[str, int] = {}
    for (set_id, _), entry_count in page_counts.items():
        fetched_pages_by_set[set_id] = fetched_pages_by_set.get(set_id, 0) + 1
        fetched_danmaku_by_set[set_id] = fetched_danmaku_by_set.get(set_id, 0) + entry_count

    for set_id, total_pages in total_pages_by_set.items():
        fetched_pages = fetched_pages_by_set.get(set_id, 0)
        expected_count = total_danmaku_by_set.get(set_id, 0)
        fetched_count = fetched_danmaku_by_set.get(set_id, 0)
        if fetched_pages < total_pages or (
            fetched_count < expected_count
            and not any(page["set_id"] == set_id for page in failed_pages)
        ):
            failed_pages.append({
                "set_id": set_id,
                "page_no": None,
                "error": (
                    "incomplete Manbo danmaku pages: "
                    f"pages={fetched_pages}/{total_pages}, entries={fetched_count}/{expected_count}"
                ),
            })

    failed_set_ids = {str(page["set_id"]) for page in failed_pages}
    for set_id in paid_set_ids:
        if set_id not in attempted_sets:
            continue
        observed = set_id in fetched_pages_by_set
        complete = (
            set_id in total_pages_by_set
            and str(set_id) not in failed_set_ids
            and fetched_pages_by_set.get(set_id, 0) == total_pages_by_set[set_id]
            and fetched_danmaku_by_set.get(set_id, 0) >= total_danmaku_by_set[set_id]
        )
        record_episode_detail(
            "manbo", drama_id, set_id, state.get("episode_titles", {}).get(set_id, ""),
            fetched_danmaku_by_set.get(set_id, 0) if observed else None, complete,
        )

    elapsed_seconds = time.perf_counter() - started
    return {
        "drama_id": str(drama_id),
        "title": title,
        "paid_set_count": len(paid_set_ids),
        "total_pages": sum(total_pages_by_set.values()),
        "fetched_pages": sum(fetched_pages_by_set.values()),
        "unique_user_count": len(users),
        "failed_page_count": len(failed_pages),
        "failed_pages": failed_pages,
        "page_size": page_size,
        "page_concurrency": page_concurrency,
        "elapsed_seconds": round(elapsed_seconds, 3),
        "elapsed": str(timedelta(seconds=elapsed_seconds)),
        "total_danmaku": sum(total_danmaku_by_set.values()),
        "fetched_danmaku": sum(fetched_danmaku_by_set.values()),
    }


def fetch_one_manbo_danmaku_count(
    drama_id: str,
    *,
    request_json=request_manbo_json,
    progress: dict | None = None,
    entry: dict | None = None,
) -> tuple[str, int]:
    """Return (drama_id, paid_danmaku_uid_count) for one Manbo drama."""
    result = fetch_manbo_paid_danmaku_benchmark(
        drama_id,
        request_json=request_json,
        page_concurrency=MANBO_DANMAKU_PAGE_CONCURRENCY,
        progress=progress,
    )
    if entry is not None and result.get("paid_set_count") is not None:
        assign_fetched_metric(entry, "PaidEpisodesCount", int(result["paid_set_count"]))
    print(
        f"    [danmaku] manbo drama {drama_id}: paid_sets={result.get('paid_set_count', 0)} "
        f"total_pages={result.get('total_pages', 0)} fetched_pages={result.get('fetched_pages', 0)} "
        f"declared_danmaku={result.get('total_danmaku', 0)} fetched_danmaku={result.get('fetched_danmaku', 0)} "
        f"unique_users={result.get('unique_user_count', 0)} failed_pages={result.get('failed_page_count', 0)}"
    )
    failed_pages = result.get("failed_pages") or []
    if failed_pages:
        raise RuntimeError(f"failed Manbo danmaku pages for {drama_id}: {failed_pages!r}")
    if progress is not None:
        progress.clear()
    return (
        drama_id,
        int(result.get("unique_user_count") or 0),
    )


def fetch_manbo_danmaku_details(
    drama_ids: set[str],
    store: dict,
    *,
    force: bool,
) -> None:
    """Refresh paid danmaku UID counts for selected Manbo dramas."""
    manbo_dramas = store["manbo"].setdefault("dramas", {})
    targets = []
    for drama_id in drama_ids:
        entry = manbo_dramas.get(drama_id, {})
        if should_refresh_only_danmaku_entry(entry, force=force):
            targets.append(drama_id)

    print(f"  [manbo] paid danmaku IDs: total={len(drama_ids)}, update={len(targets)}")
    if not targets:
        return

    save_counter = 0
    failed_danmaku_ids: set[str] = set()
    danmaku_progress: dict[str, dict] = {str(drama_id): {} for drama_id in targets}
    episode_counts: dict[str, dict] = {str(drama_id): {} for drama_id in targets}
    workers = max(1, min(MANBO_DANMAKU_DRAMA_CONCURRENCY, len(targets)))
    with ThreadPoolExecutor(max_workers=workers) as executor:
        future_to_drama = {
            executor.submit(
                fetch_one_manbo_danmaku_count, drama_id, progress=danmaku_progress[str(drama_id)],
                entry=episode_counts[str(drama_id)],
            ): drama_id
            for drama_id in sorted(targets)
        }
        completed = 0
        for future in as_completed(future_to_drama):
            drama_id = future_to_drama[future]
            completed += 1
            entry = manbo_dramas.get(drama_id, {})
            try:
                _, uid_count = future.result()
                assign_manbo_danmaku_uid_count(entry, drama_id, uid_count)
                entry["fetched_at"] = now_iso()
                print(
                    f"  [manbo] ({completed}/{len(targets)}) drama {drama_id}: "
                    f"{uid_count} paid danmaku IDs"
                )
            except Exception as exc:
                print(f"  [manbo] ({completed}/{len(targets)}) ERROR on {drama_id}: {exc}")
                failed_danmaku_ids.add(str(drama_id))
            if "PaidEpisodesCount" in episode_counts[str(drama_id)]:
                assign_fetched_metric(entry, "PaidEpisodesCount", episode_counts[str(drama_id)]["PaidEpisodesCount"])
            entry.pop("danmaku_paid_episode_count", None)
            manbo_dramas[drama_id] = entry
            save_counter += 1
            if save_counter >= 5:
                save_json(RANKS_PATH, store)
                save_counter = 0
    if save_counter > 0:
        save_json(RANKS_PATH, store)

    def retry_one_danmaku(drama_id: str) -> None:
        entry = manbo_dramas.get(str(drama_id), {})
        _, uid_count = fetch_one_manbo_danmaku_count(
            str(drama_id), progress=danmaku_progress[str(drama_id)], entry=entry
        )
        assign_manbo_danmaku_uid_count(entry, str(drama_id), uid_count)
        entry["fetched_at"] = now_iso()
        entry.pop("danmaku_paid_episode_count", None)
        manbo_dramas[str(drama_id)] = entry
        save_json(RANKS_PATH, store)

    def mark_danmaku_failed(drama_id: str) -> None:
        entry = manbo_dramas.get(str(drama_id), {})
        record_unavailable_danmaku_count(entry)
        entry.pop("danmaku_paid_episode_count", None)
        manbo_dramas[str(drama_id)] = entry
        save_json(RANKS_PATH, store)

    retry_failed_danmaku_ids(
        "manbo",
        failed_danmaku_ids,
        retry_one_danmaku,
        mark_failed=mark_danmaku_failed,
    )


# ---------------------------------------------------------------------------
# Phase 6: Upstash CV lookup
# ---------------------------------------------------------------------------

def catalog_name_from_missevan(node: dict) -> str | None:
    value = node.get("catalog")
    if value in (None, ""):
        return None
    try:
        return MISSEVAN_CATALOG_NAME_BY_ID.get(int(value))
    except (TypeError, ValueError):
        return None


def catalog_name_from_manbo(record: dict) -> str | None:
    name = str(record.get("catalogName") or "").strip()
    if name:
        return MANBO_CATALOG_NAME_ALIASES.get(name, name)
    value = record.get("catalog")
    if value in (None, ""):
        return None
    try:
        return MANBO_CATALOG_NAME_BY_ID.get(int(value))
    except (TypeError, ValueError):
        return None


def truthy_member_value(value: object) -> bool:
    if value is True:
        return True
    if isinstance(value, (int, float)) and value == 1:
        return True
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes"}
    return False


def pay_status_from_metadata(source: dict) -> str | None:
    needpay = source.get("needpay")
    if needpay is False:
        return "免费"
    if needpay is True:
        if truthy_member_value(source.get("is_member")) or truthy_member_value(source.get("vipFree")):
            return "会员"
        return "付费"
    return None


def metadata_create_time(source: dict) -> str | None:
    value = str(source.get("createTime") or "").strip()
    return value or None


def update_metadata_fields(entry: dict, *, catalog_name: str | None, pay_status: str | None, create_time: str | None) -> None:
    if catalog_name is not None:
        entry["catalogName"] = catalog_name
    else:
        entry.setdefault("catalogName", None)
    if pay_status is not None:
        entry["payStatus"] = pay_status
    else:
        entry.setdefault("payStatus", None)
    if create_time is not None:
        entry["createTime"] = create_time
    else:
        entry.setdefault("createTime", None)


def manbo_main_cv_names(record: dict) -> list[str] | None:
    return manbo_main_cv_display_names(record) or None


def archived_drama_ids(payload: object, *, platform: str, key: str) -> set[str]:
    if payload in (None, ""):
        raise RuntimeError(f"Failed to load {key}: archive payload is missing")
    archive = decode_archive_payload(payload, platform, key=key)
    records = archive["records"]
    return {str(drama_id) for drama_id in records if is_numeric_drama_id(drama_id)}


def load_archived_drama_ids() -> dict[str, set[str]]:
    print("  [upstash] loading archived drama IDs ...")
    archived_by_platform: dict[str, set[str]] = {}
    for platform in ("missevan", "manbo"):
        key = f"{platform}:info:archive:v1"
        payload = _load_upstash_json_strict(key)
        archived_by_platform[platform] = archived_drama_ids(payload, platform=platform, key=key)
    return archived_by_platform


def filter_archived_dramas(
    store: dict,
    *,
    archived_by_platform: dict[str, set[str]] | None = None,
) -> dict[str, set[str]]:
    """Apply visibility exclusions and clear forbidden library CVs before publishing."""
    if archived_by_platform is None:
        archived_by_platform = load_archived_drama_ids()
    # Shared by normal, only-danmaku and direct publication paths.
    clear_library_excluded_maincvs(store)
    for platform in PLATFORMS:
        blocked = rank_excluded_drama_ids(platform)
        dramas = (store.get(platform) or {}).get("dramas")
        if isinstance(dramas, dict):
            for drama_id in blocked:
                dramas.pop(drama_id, None)
        remove_drama_ids_from_rank_items(store, platform, blocked)
    for platform, archived_ids in archived_by_platform.items():
        if not archived_ids:
            continue
        platform_dramas = (store.get(platform) or {}).get("dramas")
        if isinstance(platform_dramas, dict):
            for drama_id in archived_ids:
                platform_dramas.pop(drama_id, None)
        remove_drama_ids_from_rank_items(store, platform, archived_ids)
    return archived_by_platform


def lookup_cvs(store: dict) -> None:
    """Look up main CVs and metadata from Upstash info stores, registering unknown IDs."""
    missevan_dramas = store["missevan"].get("dramas") or {}
    manbo_dramas = store["manbo"].get("dramas") or {}

    if not missevan_dramas and not manbo_dramas:
        print("  [upstash] no dramas to look up CVs for")
        return

    # Load info stores from Upstash
    print("  [upstash] loading missevan:info:v2 ...")
    missevan_info = _load_upstash_json("missevan:info:v2") or {}
    print("  [upstash] loading manbo:info:v2 ...")
    manbo_info_raw = _load_upstash_json("manbo:info:v2") or {}
    manbo_records = manbo_info_raw.get("records") or []
    manbo_by_id: dict[str, dict] = {str(r.get("dramaId", "")): r for r in manbo_records}

    new_missevan: list[str] = []
    new_manbo: list[str] = []

    # Missevan CV lookup
    for drama_id, entry in missevan_dramas.items():
        if is_excluded_drama("missevan", drama_id):
            entry["maincvs"] = None
            continue
        if not is_numeric_drama_id(drama_id):
            print(f"  [upstash] WARN: ignored invalid 猫耳 dramaId={drama_id!r}")
            entry.setdefault("maincvs", None)
            update_metadata_fields(entry, catalog_name=None, pay_status=None, create_time=None)
            continue
        node = missevan_info.get(str(drama_id))
        if node:
            entry["maincvs"] = [
                cv_entry["display_name"] or str(cv_entry["cv_id"])
                for cv_entry in missevan_main_cv_entries(node)
            ] or None
            update_metadata_fields(
                entry,
                catalog_name=catalog_name_from_missevan(node),
                pay_status=pay_status_from_metadata(node),
                create_time=metadata_create_time(node),
            )
            if not normalize(node.get("cover")):
                new_missevan.append(str(drama_id))
        else:
            entry.setdefault("maincvs", None)
            update_metadata_fields(entry, catalog_name=None, pay_status=None, create_time=None)
            new_missevan.append(str(drama_id))

    # Manbo CV lookup
    for drama_id, entry in manbo_dramas.items():
        if is_excluded_drama("manbo", drama_id):
            entry["maincvs"] = None
            continue
        if not is_numeric_drama_id(drama_id):
            print(f"  [upstash] WARN: ignored invalid 漫播 dramaId={drama_id!r}")
            entry.setdefault("maincvs", None)
            update_metadata_fields(entry, catalog_name=None, pay_status=None, create_time=None)
            continue
        record = manbo_by_id.get(drama_id)
        if record:
            entry["maincvs"] = manbo_main_cv_names(record)
            update_metadata_fields(
                entry,
                catalog_name=catalog_name_from_manbo(record),
                pay_status=pay_status_from_metadata(record),
                create_time=metadata_create_time(record),
            )
            if not normalize(record.get("cover")):
                new_manbo.append(drama_id)
        else:
            entry.setdefault("maincvs", None)
            update_metadata_fields(entry, catalog_name=None, pay_status=None, create_time=None)
            new_manbo.append(drama_id)

    # Register unknown IDs to queue
    if new_missevan or new_manbo:
        print(f"  [upstash] registering new IDs: missevan={len(new_missevan)}, manbo={len(new_manbo)}")
        try:
            append_new_drama_ids_atomic(new_missevan, new_manbo)
        except Exception as exc:
            print(f"  [upstash] WARN: failed to update queue: {exc}")
    else:
        print("  [upstash] all drama IDs found in info stores")


def _load_upstash_json(key: str) -> dict | list | None:
    try:
        return _load_upstash_json_strict(key)
    except Exception as exc:
        print(f"  [upstash] WARN: failed to load {key}: {exc}")
        return None


def _load_upstash_json_strict(key: str) -> dict | list | None:
    try:
        raw = upstash_request(["GET", key])
        if raw in (None, ""):
            return None
        if isinstance(raw, str):
            return json.loads(raw)
        return raw
    except Exception as exc:
        raise RuntimeError(f"Failed to load {key}: {exc}") from exc


def _load_normal_trend_v2_strict(platform: str) -> dict:
    key = NORMAL_TREND_V2_KEYS[platform]
    try:
        raw = upstash_request(["HGETALL", key])
    except Exception as exc:
        raise RuntimeError(f"Failed to load {key}: {exc}") from exc
    if not isinstance(raw, list) or len(raw) % 2:
        raise RuntimeError(f"Failed to load {key}: expected an HGETALL array")
    fields: dict[str, object] = {}
    meta: dict = {}
    source_meta_raw: str | None = None
    for index in range(0, len(raw), 2):
        field = str(raw[index])
        value = raw[index + 1]
        if not isinstance(value, str):
            raise RuntimeError(f"Failed to load {key}: field {field!r} is not a string")
        parsed = json.loads(value)
        if field == "__meta__":
            if isinstance(parsed, dict):
                meta = parsed
                source_meta_raw = value
        else:
            fields[field] = parsed
    dates: set[str] = set()
    for entry in fields.values():
        samples = entry.get("samples") if isinstance(entry, dict) else None
        if isinstance(samples, dict):
            dates.update(str(sample_date) for sample_date in samples)
    return {
        "version": 2,
        "platform": platform,
        "updated_at": meta.get("updated_at"),
        "dates": sorted(dates),
        "dramas": fields,
        "_source_meta": meta,
        "_source_meta_raw": source_meta_raw,
    }


# ---------------------------------------------------------------------------
# Null danmaku repair mode
# ---------------------------------------------------------------------------

def is_empty_danmaku_value(value: object) -> bool:
    """Return True for missing/blank danmaku values while preserving valid zero counts."""
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip() == ""
    return False


def is_missevan_danmaku_not_required(value: object) -> bool:
    return isinstance(value, str) and value.strip() == MISSEVAN_DANMAKU_NOT_REQUIRED


def apply_missevan_danmaku_not_required(store: dict, drama_ids: set[str]) -> None:
    """Mark Missevan dramas that intentionally do not need danmaku collection."""
    dramas = store.setdefault("missevan", {}).setdefault("dramas", {})
    for drama_id in drama_ids:
        entry = dramas.get(str(drama_id))
        if not isinstance(entry, dict):
            entry = {}
            dramas[str(drama_id)] = entry
        entry["danmaku_uid_count"] = MISSEVAN_DANMAKU_NOT_REQUIRED


def select_missevan_detail_ids(
    drama_ids: set[str],
    existing_dramas: dict,
    danmaku_ids: set[str],
    *,
    force: bool,
) -> tuple[set[str], int]:
    """Select stale details plus marked dramas that became danmaku-eligible."""
    to_update, _skipped = select_stale_ids(drama_ids, existing_dramas, force=force)
    for drama_id in danmaku_ids:
        entry = existing_dramas.get(str(drama_id)) if isinstance(existing_dramas, dict) else None
        if isinstance(entry, dict) and is_missevan_danmaku_not_required(entry.get("danmaku_uid_count")):
            to_update.add(str(drama_id))
    return to_update, len(drama_ids) - len(to_update)


def resolve_repair_history_date(platform: str) -> str:
    if platform not in NORMAL_TREND_V2_KEYS:
        raise ValueError(f"Unsupported platform: {platform}")
    trend = _load_normal_trend_v2_strict(platform)
    dates = [
        str(value)
        for value in ((trend or {}).get("dates") or [])
        if value not in (None, "")
    ] if isinstance(trend, dict) else []
    if dates:
        return max(dates)
    latest = _load_upstash_json_strict("ranks:latest")
    if isinstance(latest, dict):
        return _history_date_from_store_meta(latest)[0]
    raise RuntimeError(f"No rank trend date or required ranks:latest timestamp found for {platform}.")


def _add_repair_source(targets: set[str], sources: dict[str, list[str]], drama_id: str, source: str) -> None:
    targets.add(drama_id)
    source_list = sources.setdefault(drama_id, [])
    if source not in source_list:
        source_list.append(source)


def _entry_has_empty_danmaku(entry: object) -> bool:
    if not isinstance(entry, dict):
        return False
    value = entry.get("danmaku_uid_count")
    if is_missevan_danmaku_not_required(value):
        return False
    if "danmaku_uid_count" not in entry:
        return True
    return is_empty_danmaku_value(value)


def _collect_rank_memberships(ranks: object) -> dict[str, set[str]]:
    memberships: dict[str, set[str]] = {}
    if not isinstance(ranks, dict):
        return memberships
    for rank_key, rank in ranks.items():
        if not isinstance(rank, dict):
            continue
        for item in rank.get("items") or []:
            for drama_id in _rank_item_drama_ids(item):
                memberships.setdefault(drama_id, set()).add(str(rank_key))
    return memberships


def _merge_rank_memberships(target: dict[str, set[str]], source: dict[str, set[str]]) -> None:
    for drama_id, rank_keys in source.items():
        target.setdefault(drama_id, set()).update(rank_keys)


def _manbo_rank_memberships_from_payloads(payloads: dict[str, object], history_date: str) -> dict[str, set[str]]:
    memberships: dict[str, set[str]] = {}

    latest = payloads.get("latest")
    latest_manbo = latest.get("manbo") if isinstance(latest, dict) else None
    if isinstance(latest_manbo, dict):
        _merge_rank_memberships(memberships, _collect_rank_memberships(latest_manbo.get("ranks")))

    trend = payloads.get("trend")
    trend_dramas = trend.get("dramas") if isinstance(trend, dict) else None
    if isinstance(trend_dramas, dict):
        for drama_id, entry in trend_dramas.items():
            if not isinstance(entry, dict):
                continue
            samples = entry.get("samples")
            sample = samples.get(history_date) if isinstance(samples, dict) else None
            ranks = sample.get("ranks") if isinstance(sample, dict) else None
            if not isinstance(ranks, list):
                continue
            for rank in ranks:
                if not isinstance(rank, dict):
                    continue
                rank_key = rank.get("key")
                if rank_key not in (None, ""):
                    memberships.setdefault(str(drama_id), set()).add(str(rank_key))

    return memberships


def _drop_manbo_peak_only_targets(
    targets: set[str],
    sources: dict[str, list[str]],
    payloads: dict[str, object],
    history_date: str,
) -> None:
    memberships = _manbo_rank_memberships_from_payloads(payloads, history_date)
    ongoing_ids = extract_ongoing_ids(payloads.get("ongoing"))
    for drama_id, rank_keys in list(memberships.items()):
        if drama_id in targets and drama_id not in ongoing_ids and rank_keys and rank_keys <= {"peak"}:
            targets.discard(drama_id)
            sources.pop(drama_id, None)


def collect_null_danmaku_ids_from_layers(
    platform: str,
    history_date: str,
    *,
    all_null_danmaku: bool = False,
) -> tuple[set[str], dict[str, list[str]], dict[str, object]]:
    if platform not in PLATFORMS:
        raise ValueError(f"Unsupported platform: {platform}")

    latest = _load_upstash_json_strict("ranks:latest")
    if not isinstance(latest, dict):
        raise RuntimeError("Required rank data is missing or invalid: ranks:latest")
    payloads: dict[str, object] = {
        "latest": latest,
        "trend": _load_normal_trend_v2_strict(platform),
    }
    archived_by_platform = load_archived_drama_ids()
    payloads["archived"] = archived_by_platform
    latest_payload = payloads.get("latest")
    if isinstance(latest_payload, dict):
        filter_archived_dramas(
            latest_payload,
            archived_by_platform=archived_by_platform,
        )
    if platform == "manbo" or not all_null_danmaku:
        payloads["ongoing"] = _load_required_ongoing_payload(platform)
    targets: set[str] = set()
    sources: dict[str, list[str]] = {}

    latest = payloads.get("latest")
    latest_platform = latest.get(platform) if isinstance(latest, dict) else None
    latest_dramas = latest_platform.get("dramas") if isinstance(latest_platform, dict) else None
    if isinstance(latest_dramas, dict):
        for drama_id, entry in latest_dramas.items():
            if _entry_has_empty_danmaku(entry):
                _add_repair_source(targets, sources, str(drama_id), "latest")

    trend = payloads.get("trend")
    trend_dramas = trend.get("dramas") if isinstance(trend, dict) else None
    if isinstance(trend_dramas, dict):
        for drama_id, entry in trend_dramas.items():
            if str(drama_id) in archived_by_platform.get(platform, set()):
                continue
            if not isinstance(entry, dict):
                continue
            samples = entry.get("samples")
            if not isinstance(samples, dict) or history_date not in samples:
                continue
            sample = samples.get(history_date)
            metrics_sample = sample.get("metrics") if isinstance(sample, dict) else None
            if not isinstance(metrics_sample, dict) or "danmaku_uid_count" not in metrics_sample:
                _add_repair_source(targets, sources, str(drama_id), "trend")
            elif is_empty_danmaku_value(metrics_sample.get("danmaku_uid_count")):
                _add_repair_source(targets, sources, str(drama_id), "trend")

    if platform == "missevan":
        not_required_ids: set[str] = set()
        if isinstance(latest_dramas, dict):
            not_required_ids.update(
                str(drama_id)
                for drama_id, entry in latest_dramas.items()
                if isinstance(entry, dict)
                and is_missevan_danmaku_not_required(entry.get("danmaku_uid_count"))
            )
        if isinstance(trend_dramas, dict):
            for drama_id, entry in trend_dramas.items():
                samples = entry.get("samples") if isinstance(entry, dict) else None
                sample = samples.get(history_date) if isinstance(samples, dict) else None
                metrics = sample.get("metrics") if isinstance(sample, dict) else None
                if isinstance(metrics, dict) and is_missevan_danmaku_not_required(metrics.get("danmaku_uid_count")):
                    not_required_ids.add(str(drama_id))
        targets.difference_update(not_required_ids)
        for drama_id in not_required_ids:
            sources.pop(drama_id, None)

    if platform == "manbo":
        _drop_manbo_peak_only_targets(targets, sources, payloads, history_date)

    if not all_null_danmaku:
        latest_payload = payloads["latest"]
        ongoing_payload = payloads.get("ongoing")
        assert isinstance(latest_payload, dict) and isinstance(ongoing_payload, dict)
        current_scope = collect_current_danmaku_scope_ids(platform, latest_payload, ongoing_payload)
        current_scope.difference_update(archived_by_platform.get(platform, set()))
        targets.intersection_update(current_scope)
        sources = {drama_id: sources[drama_id] for drama_id in targets}

    targets.difference_update(excluded_drama_ids(platform))
    sources = {drama_id: sources[drama_id] for drama_id in targets}
    return targets, sources, payloads


def _payload_drama_entry(payloads: dict[str, object], layer: str, platform: str, drama_id: str) -> dict | None:
    payload = payloads.get(layer)
    if layer == "latest" and isinstance(payload, dict):
        platform_payload = payload.get(platform)
        dramas = platform_payload.get("dramas") if isinstance(platform_payload, dict) else None
        entry = dramas.get(drama_id) if isinstance(dramas, dict) else None
        return entry if isinstance(entry, dict) else None
    if layer == "trend" and isinstance(payload, dict):
        dramas = payload.get("dramas")
        entry = dramas.get(drama_id) if isinstance(dramas, dict) else None
        return entry if isinstance(entry, dict) else None
    return None


def _source_metric_entry(payloads: dict[str, object], platform: str, history_date: str, drama_id: str) -> dict:
    merged: dict[str, object] = {}
    for layer in ("latest", "trend"):
        entry = _payload_drama_entry(payloads, layer, platform, drama_id)
        if not isinstance(entry, dict):
            continue
        if layer == "trend":
            for field in ("name", "cover", "maincvs", "catalogName", "payStatus", "createTime", "updated_at"):
                value = entry.get(field)
                if value not in (None, "") and field not in merged:
                    merged[field] = value
            samples = entry.get("samples")
            sample = samples.get(history_date) if isinstance(samples, dict) else None
            sample_metrics = sample.get("metrics") if isinstance(sample, dict) else None
            if isinstance(sample_metrics, dict):
                for field in DANMAKU_REPAIR_COPY_FIELDS:
                    value = sample_metrics.get(field)
                    if value not in (None, "") and field not in merged:
                        merged[field] = value
            continue
        for field in DANMAKU_REPAIR_COPY_FIELDS:
            value = entry.get(field)
            if value not in (None, "") and field not in merged:
                merged[field] = value
    merged.setdefault("name", drama_id)
    return merged


def _ensure_repair_latest_payload(payload: object, generated_at: str, platform: str) -> dict:
    result = payload if isinstance(payload, dict) else {}
    result.setdefault("_meta", {})
    if isinstance(result["_meta"], dict):
        result["_meta"]["updated_at"] = generated_at
    platform_payload = result.get(platform)
    if not isinstance(platform_payload, dict):
        platform_payload = {}
        result[platform] = platform_payload
    platform_payload.setdefault("ranks", {})
    platform_payload.setdefault("dramas", {})
    if not isinstance(platform_payload["dramas"], dict):
        platform_payload["dramas"] = {}
    return result


def _ensure_repair_trend_payload(payload: object, platform: str, history_date: str, generated_at: str) -> dict:
    result = payload if isinstance(payload, dict) else {}
    result["version"] = result.get("version") or 1
    result["platform"] = result.get("platform") or platform
    result["updated_at"] = generated_at
    dates = [str(value) for value in (result.get("dates") or []) if value not in (None, "")]
    dates.append(history_date)
    result["dates"] = sorted(set(dates))
    result.setdefault("dramas", {})
    if not isinstance(result["dramas"], dict):
        result["dramas"] = {}
    return result


def _load_repair_publish_sources(platform: str) -> tuple[str, dict, dict]:
    """Read fresh publication bases after fetching, retaining their CAS versions."""
    raw = upstash_request(["GET", "ranks:latest"])
    if not isinstance(raw, str):
        raise RuntimeError("Required ranks:latest snapshot is missing or invalid")
    latest = json.loads(raw)
    if not isinstance(latest, dict):
        raise RuntimeError("Required ranks:latest snapshot is not an object")
    return raw, latest, _load_normal_trend_v2_strict(platform)


def _repair_danmaku_slot_writable(current: dict, original: dict | None, *, trend: bool = False) -> bool:
    """Allow a fresh count unless another task has already supplied a newer value."""
    current_metrics = current.get("metrics") if trend else current
    original_metrics = original.get("metrics") if trend and isinstance(original, dict) else original
    current_metrics = current_metrics if isinstance(current_metrics, dict) else {}
    original_metrics = original_metrics if isinstance(original_metrics, dict) else {}
    value = current_metrics.get("danmaku_uid_count")
    if is_missevan_danmaku_not_required(value):
        return False
    if is_empty_danmaku_value(value):
        return True
    timestamp = "generated_at" if trend else "fetched_at"
    return (
        isinstance(original, dict)
        and value == original_metrics.get("danmaku_uid_count")
        and current.get(timestamp) == original.get(timestamp)
        and (current.get("_metric_fetched_at") or {}).get("danmaku_uid_count")
        == (original.get("_metric_fetched_at") or {}).get("danmaku_uid_count")
    )


def write_repaired_danmaku_layers(
    platform: str,
    history_date: str,
    repaired_counts: dict[str, int],
    loaded_payloads: dict[str, object],
) -> None:
    if not repaired_counts:
        return
    if platform not in PLATFORMS:
        raise ValueError(f"Unsupported platform: {platform}")

    generated_at = now_iso()
    source_latest_raw, current_latest, current_trend = _load_repair_publish_sources(platform)
    latest_payload = _ensure_repair_latest_payload(current_latest, generated_at, platform)
    # Skip newly archived IDs, without filtering or rewriting either platform's ranks.
    archived_ids = load_archived_drama_ids().get(platform, set())
    trend_payload = _ensure_repair_trend_payload(
        current_trend,
        platform,
        history_date,
        generated_at,
    )

    latest_dramas = latest_payload[platform]["dramas"]
    trend_dramas = trend_payload["dramas"]
    current_payloads = {"latest": latest_payload, "trend": trend_payload}
    changed = False

    for drama_id, count in sorted(repaired_counts.items()):
        if drama_id in archived_ids:
            continue
        original_entry = _payload_drama_entry(loaded_payloads, "latest", platform, drama_id)
        if original_entry is not None and drama_id not in latest_dramas:
            # Another task deleted the drama while the network fetch was running.
            continue
        source_entry = _source_metric_entry(current_payloads, platform, history_date, drama_id)

        latest_entry = latest_dramas.setdefault(drama_id, dict(source_entry))
        if isinstance(latest_entry, dict) and _repair_danmaku_slot_writable(latest_entry, original_entry):
            for field, value in source_entry.items():
                latest_entry.setdefault(field, value)
            latest_entry["danmaku_uid_count"] = count
            latest_entry["fetched_at"] = generated_at
            changed = True

        trend_entry = trend_dramas.setdefault(drama_id, {"version": 2, "id": drama_id, "name": source_entry.get("name") or drama_id})
        if isinstance(trend_entry, dict):
            trend_entry["id"] = str(trend_entry.get("id") or drama_id)
            trend_entry.setdefault("name", str(source_entry.get("name") or drama_id))
            for field in TREND_DRAMA_FIELDS:
                if field in source_entry:
                    trend_entry.setdefault(field, source_entry[field])
            samples = trend_entry.setdefault("samples", {})
            if not isinstance(samples, dict):
                samples = {}
                trend_entry["samples"] = samples
            sample = samples.setdefault(history_date, {"metrics": {}, "ranks": []})
            if not isinstance(sample, dict):
                sample = {"metrics": {}, "ranks": []}
                samples[history_date] = sample
            sample_metrics = sample.setdefault("metrics", {})
            if not isinstance(sample_metrics, dict):
                sample_metrics = {}
                sample["metrics"] = sample_metrics
            # This repair fetches only danmaku; cached metrics may belong to another date.
            # Preserve other target-day metrics, including explicit nulls and missing fields.
            original_trend = _payload_drama_entry(loaded_payloads, "trend", platform, drama_id)
            original_samples = original_trend.get("samples") if isinstance(original_trend, dict) else None
            original_sample = original_samples.get(history_date) if isinstance(original_samples, dict) else None
            if _repair_danmaku_slot_writable(sample, original_sample, trend=True):
                sample.setdefault("ranks", [])
                sample["generated_at"] = generated_at
                sample_metrics["danmaku_uid_count"] = count
                sample.pop("danmaku_uid_unavailable", None)
                changed = True

    if not changed:
        print(f"[ok] {platform} danmaku already repaired or removed; nothing to publish")
        return
    # Repairs bypass upload_rank_outputs() and publish freshly merged bases.
    clear_library_excluded_maincvs(latest_payload)
    clear_library_excluded_maincvs({platform: {"dramas": trend_dramas}})
    publish_repaired_rank_snapshot(
        platform, latest_payload, trend_payload,
        source_latest_raw=source_latest_raw, upstash=upstash_request,
    )
    print(f"[ok] repaired {platform} latest and trend atomically")


def _refresh_missevan_danmaku(
    requester: MissevanRequester, drama_id: str, entry: dict, *, daily_retry: bool = False,
    load_library: Callable[[], dict] = _load_missevan_active_library,
) -> None:
    url = f"https://www.missevan.com/dramaapi/getdrama?drama_id={drama_id}"
    try:
        data = requester.request_json(url)
    except requests.HTTPError as exc:
        if not _is_missevan_http_403(exc):
            raise
        paid_sounds = _saved_missevan_paid_sound_ids(drama_id, load_library)
        if paid_sounds is None:
            raise
        print(f"    [danmaku] drama {drama_id}: HTTP 403; using paidSoundIds from Upstash")
        _fetch_missevan_danmaku_by_sound_ids(
            paid_sounds, entry, drama_id=drama_id, preserve_paid_timestamp=daily_retry,
        )
        return
    info = data.get("info") if isinstance(data, dict) else None
    if daily_retry:
        drama = info.get("drama") if isinstance(info, dict) else None
        if not isinstance(drama, dict) or not normalize(drama.get("name")):
            raise DanmakuRefreshError(f"Missevan drama {drama_id}: missing drama detail or title")
        returned_id = normalize(drama.get("id"))
        if returned_id and returned_id != drama_id:
            raise DanmakuRefreshError(f"Missevan drama {drama_id}: detail returned drama {returned_id}")
        _check_missevan_rank_catalog(drama_id, drama.get("catalog"))
    groups = info.get("episodes") if isinstance(info, dict) else None
    episodes = groups.get("episode") if isinstance(groups, dict) else None
    _fetch_missevan_danmaku(requester, episodes, entry, drama_id=drama_id, preserve_paid_timestamp=daily_retry)


def fetch_one_missevan_danmaku_count(
    drama_id: str, requester: MissevanRequester | None = None, *,
    load_library: Callable[[], dict] = _load_missevan_active_library,
) -> tuple[str, int]:
    entry: dict = {}
    _refresh_missevan_danmaku(requester or MissevanRequester(), drama_id, entry, load_library=load_library)
    return str(drama_id), entry["danmaku_uid_count"]


def _repair_one_danmaku(
    platform: str,
    drama_id: str,
    requester: MissevanRequester | None = None,
    *,
    progress: dict | None = None,
    load_library: Callable[[], dict] = _load_missevan_active_library,
) -> tuple[str, int]:
    if platform == "missevan":
        return fetch_one_missevan_danmaku_count(drama_id, requester, load_library=load_library)
    if platform == "manbo":
        return fetch_one_manbo_danmaku_count(drama_id, progress=progress)
    raise ValueError(f"Unsupported platform: {platform}")


def repair_null_danmaku_for_platform(
    platform: str,
    history_date: str,
    *,
    attempts: int = DANMAKU_DRAMA_RETRY_ATTEMPTS,
    dry_run: bool = False,
    all_null_danmaku: bool = False,
) -> dict[str, object]:
    targets, sources, payloads = collect_null_danmaku_ids_from_layers(
        platform,
        history_date,
        all_null_danmaku=all_null_danmaku,
    )
    sorted_targets = sorted(targets)
    print(f"[repair-null-danmaku] {platform} date={history_date} targets={len(sorted_targets)}")
    for drama_id in sorted_targets:
        print(f"  [{platform}] target {drama_id}: sources={','.join(sources.get(drama_id, []))}")

    if dry_run or not sorted_targets:
        if not sorted_targets:
            print(f"  [{platform}] no empty danmaku entries")
        return {"platform": platform, "date": history_date, "targets": sorted_targets, "repaired": {}, "failed": []}

    requester = MissevanRequester() if platform == "missevan" else None
    active_library = cache(_load_missevan_active_library)
    repaired: dict[str, int] = {}
    failed: set[str] = set()
    danmaku_progress: dict[str, dict] = {}

    def fetch_one(drama_id: str) -> tuple[str, int]:
        if platform == "manbo":
            return _repair_one_danmaku(
                platform, drama_id, requester, progress=danmaku_progress.setdefault(drama_id, {})
            )
        return _repair_one_danmaku(platform, drama_id, requester, load_library=active_library)

    for idx, drama_id in enumerate(sorted_targets, 1):
        try:
            _, count = fetch_one(drama_id)
            repaired[drama_id] = count
            print(f"  [{platform}] ({idx}/{len(sorted_targets)}) drama {drama_id}: {count} danmaku IDs")
        except RuntimeError as exc:
            if "HTTP_418" in str(exc):
                if repaired:
                    write_repaired_danmaku_layers(platform, history_date, repaired, payloads)
                raise
            print(f"  [{platform}] ({idx}/{len(sorted_targets)}) ERROR on {drama_id}: {exc}")
            failed.add(drama_id)
        except Exception as exc:
            print(f"  [{platform}] ({idx}/{len(sorted_targets)}) ERROR on {drama_id}: {exc}")
            failed.add(drama_id)

    def retry_one_danmaku(drama_id: str) -> None:
        _, count = fetch_one(drama_id)
        repaired[str(drama_id)] = count

    try:
        still_failed = retry_failed_danmaku_ids(
            platform,
            failed,
            retry_one_danmaku,
            max_attempts=attempts,
        )
    except RuntimeError as exc:
        if "HTTP_418" in str(exc) and repaired:
            write_repaired_danmaku_layers(platform, history_date, repaired, payloads)
        raise
    for drama_id in still_failed:
        repaired.pop(str(drama_id), None)

    if repaired:
        write_repaired_danmaku_layers(platform, history_date, repaired, payloads)
    else:
        print(f"  [{platform}] no danmaku entries repaired")

    return {
        "platform": platform,
        "date": history_date,
        "targets": sorted_targets,
        "repaired": repaired,
        "failed": sorted(still_failed),
    }


def repair_null_danmaku_mode(
    *,
    platforms: tuple[str, ...] | list[str],
    attempts: int,
    dry_run: bool,
    all_null_danmaku: bool = False,
) -> dict[str, dict[str, object]]:
    results: dict[str, dict[str, object]] = {}
    for platform in platforms:
        history_date = resolve_repair_history_date(platform)
        results[platform] = repair_null_danmaku_for_platform(
            platform,
            history_date,
            attempts=attempts,
            dry_run=dry_run,
            all_null_danmaku=all_null_danmaku,
        )
    return results


# ---------------------------------------------------------------------------
# --only-danmaku mode
# ---------------------------------------------------------------------------

def only_danmaku_mode(store: dict, *, force: bool, do_missevan: bool, do_manbo: bool) -> None:
    """Only update paid danmaku UID counts for existing metric entries in ranks.json."""
    requester = MissevanRequester()

    if do_missevan:
        active_library = cache(_load_missevan_active_library)
        missevan_dramas = store["missevan"].get("dramas") or {}
        targets = []
        for drama_id, entry in missevan_dramas.items():
            if should_refresh_only_danmaku_entry(entry, force=force):
                targets.append(drama_id)
        print(
            f"[only-danmaku] missevan: {len(targets)} dramas to update "
            f"(existing={len(missevan_dramas)})"
        )
        failed_danmaku_ids: set[str] = set()
        for idx, drama_id in enumerate(sorted(targets), 1):
            print(f"  [missevan] ({idx}/{len(targets)}) danmaku for drama {drama_id} ...")
            try:
                _refresh_missevan_danmaku(requester, drama_id, missevan_dramas[drama_id], load_library=active_library)
                missevan_dramas[drama_id]["fetched_at"] = now_iso()
            except RuntimeError as exc:
                if "HTTP_418" in str(exc):
                    print(f"  [missevan] FATAL: rate limited. Saving progress and stopping.")
                    save_json(RANKS_PATH, store)
                    raise
                if isinstance(exc, DanmakuRefreshError):
                    failed_danmaku_ids.add(str(drama_id))
                print(f"  [missevan] ERROR: {exc}")
            except Exception as exc:
                print(f"  [missevan] ERROR: {exc}")
            save_json(RANKS_PATH, store)

        def retry_one_missevan_danmaku(drama_id: str) -> None:
            entry = missevan_dramas[str(drama_id)]
            _refresh_missevan_danmaku(requester, drama_id, entry, load_library=active_library)
            entry["fetched_at"] = now_iso()
            save_json(RANKS_PATH, store)

        def mark_missevan_danmaku_failed(drama_id: str) -> None:
            entry = missevan_dramas.get(str(drama_id), {})
            entry["danmaku_uid_count"] = None
            missevan_dramas[str(drama_id)] = entry
            save_json(RANKS_PATH, store)

        retry_failed_danmaku_ids(
            "missevan",
            failed_danmaku_ids,
            retry_one_missevan_danmaku,
            mark_failed=mark_missevan_danmaku_failed,
        )

    if do_manbo:
        manbo_dramas = store["manbo"].get("dramas") or {}
        existing_targets = set(manbo_dramas)
        print(
            f"[only-danmaku] manbo: {len(existing_targets)} dramas selected "
            f"(existing={len(manbo_dramas)})"
        )
        fetch_manbo_danmaku_details(existing_targets, store, force=force)




# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description="Fetch rank data from Missevan and Manbo")
    danmaku_group = parser.add_mutually_exclusive_group()
    danmaku_group.add_argument("--skip-danmaku", action="store_true", help="Skip danmaku UID counting")
    danmaku_group.add_argument("--only-danmaku", action="store_true", help="Only update danmaku UID counts for existing dramas")
    parser.add_argument("--force", action="store_true", help="Ignore 12h cache window, force refresh all")
    parser.add_argument("--benchmark-manbo-danmaku", metavar="DRAMA_ID", help="Benchmark one Manbo drama with the unified paid danmaku page queue")
    parser.add_argument("--benchmark-title", default="", help="Title to include in the Manbo benchmark output")
    parser.add_argument("--benchmark-output", default="manbo_huixin_danmaku_benchmark.json", help="Path for Manbo benchmark JSON output")
    parser.add_argument("--benchmark-page-concurrency", type=int, default=MANBO_DANMAKU_PAGE_CONCURRENCY, help="Global page concurrency for Manbo benchmark")
    parser.add_argument("--benchmark-page-size", type=int, default=MANBO_DANMAKU_PAGE_SIZE, help="Page size for Manbo benchmark")
    parser.add_argument("--backfill-missevan-peak-trend-from-latest", action="store_true", help="Backfill Missevan peak view-count trend from ranks:latest")
    parser.add_argument("--repair-null-danmaku", action="store_true", help="Repair empty danmaku UID counts within current rank and ongoing targets")
    parser.add_argument(
        "--repair-all-null-danmaku",
        action="store_true",
        help="Expand --repair-null-danmaku to all eligible empty entries in latest and trend data",
    )
    parser.add_argument("--repair-attempts", type=int, default=DANMAKU_DRAMA_RETRY_ATTEMPTS, help="Retry rounds for failed danmaku repairs")
    parser.add_argument("--dry-run", action="store_true", help="List repair targets without fetching or writing")
    parser.add_argument(
        "--resume-418-hours",
        type=float,
        default=0,
        help="Resume a compatible local HTTP 418 checkpoint within this many hours; 0 disables recovery",
    )
    platform_group = parser.add_mutually_exclusive_group()
    platform_group.add_argument("--missevan-only", action="store_true", help="Only process Missevan")
    platform_group.add_argument("--manbo-only", action="store_true", help="Only process Manbo")
    args = parser.parse_args()

    if args.repair_all_null_danmaku and not args.repair_null_danmaku:
        parser.error("--repair-all-null-danmaku requires --repair-null-danmaku")
    if args.dry_run and not args.repair_null_danmaku:
        parser.error("--dry-run requires --repair-null-danmaku")
    if args.repair_null_danmaku and (
        args.skip_danmaku
        or args.only_danmaku
        or args.force
        or args.backfill_missevan_peak_trend_from_latest
        or bool(args.benchmark_manbo_danmaku)
    ):
        parser.error("--repair-null-danmaku cannot be combined with another run mode")

    do_missevan = not args.manbo_only
    configure_episode_detail_log()
    do_manbo = not args.missevan_only
    active_platforms = tuple(
        platform
        for platform, enabled in (("missevan", do_missevan), ("manbo", do_manbo))
        if enabled
    )

    if args.repair_null_danmaku:
        print("=== Repairing null danmaku UID counts ===")
        results = repair_null_danmaku_mode(
            platforms=active_platforms,
            attempts=args.repair_attempts,
            dry_run=args.dry_run,
            all_null_danmaku=args.repair_all_null_danmaku,
        )
        repair_failed = False
        for platform, result in results.items():
            platform_failed = bool(result.get("failed"))
            repair_failed = repair_failed or platform_failed
            summary_status = "dry-run" if args.dry_run else "error" if platform_failed else "ok"
            print(
                f"[{summary_status}] repair summary {platform}: "
                f"targets={len(result.get('targets') or [])}, "
                f"repaired={len(result.get('repaired') or {})}, "
                f"failed={len(result.get('failed') or [])}"
            )
        repaired_any = any(bool(result.get("repaired")) for result in results.values())
        if not args.dry_run and repaired_any and not repair_failed:
            clear_418_checkpoint_after_publish(RANK_FETCH_418_CHECKPOINT_PATH)
        if repair_failed and not args.dry_run:
            print("[error] one or more danmaku repairs failed; 418 checkpoint retained")
        print("=== Done (repair-null-danmaku) ===")
        if repair_failed and not args.dry_run:
            raise SystemExit(1)
        return

    if args.backfill_missevan_peak_trend_from_latest:
        print("=== Backfilling Missevan peak trend from ranks:latest ===")
        history_date = backfill_missevan_peak_trend_from_latest()
        print(f"[ok] backfilled {PEAK_TREND_V2_KEY} for {history_date}")
        return

    if args.benchmark_manbo_danmaku:
        print("=== Manbo paid danmaku benchmark ===")
        result = fetch_manbo_paid_danmaku_benchmark(
            str(args.benchmark_manbo_danmaku),
            title=args.benchmark_title,
            page_size=args.benchmark_page_size,
            page_concurrency=args.benchmark_page_concurrency,
        )
        output_path = Path(args.benchmark_output)
        if not output_path.is_absolute():
            output_path = HERE / output_path
        save_json(output_path, result)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        print(f"[ok] benchmark result saved to {output_path}")
        return

    invocation = checkpoint_invocation(
        active_platforms,
        skip_danmaku=args.skip_danmaku,
        force=args.force,
    )
    checkpoint = None if args.only_danmaku else load_418_checkpoint(
        RANK_FETCH_418_CHECKPOINT_PATH,
        resume_hours=args.resume_418_hours,
        expected_platforms=active_platforms,
        skip_danmaku=args.skip_danmaku,
    )
    resumed_from_checkpoint = checkpoint is not None

    # Load or init store. A valid 418 checkpoint must win over ranks:latest.
    store = checkpoint["store"] if checkpoint is not None else load_initial_rank_store()
    store.setdefault("_meta", {})
    store.setdefault("missevan", {"ranks": {}, "dramas": {}})
    store.setdefault("manbo", {"ranks": {}, "dramas": {}})
    store["missevan"].setdefault("ranks", {})
    store["missevan"].setdefault("dramas", {})
    store["manbo"].setdefault("ranks", {})
    store["manbo"].setdefault("dramas", {})
    sanitize_rank_store(store)
    if not resumed_from_checkpoint or not store["_meta"].get("_metric_capture_started_at"):
        store["_meta"]["_metric_capture_started_at"] = now_iso()
    archived_by_platform = filter_archived_dramas(store)
    archived_missevan_ids = set(archived_by_platform.get("missevan") or set())
    archived_manbo_ids = set(archived_by_platform.get("manbo") or set())

    # --only-danmaku mode: skip everything else
    if args.only_danmaku:
        print("=== Only-danmaku mode ===")
        only_danmaku_mode(store, force=args.force, do_missevan=do_missevan, do_manbo=do_manbo)
        store["_meta"]["updated_at"] = now_iso()
        save_json(RANKS_PATH, store)
        upload_rank_outputs(
            store,
            active_platforms,
            archived_by_platform=archived_by_platform,
            include_rank_samples=False,
            include_peak_trend=False,
        )
        clear_418_checkpoint_after_publish(RANK_FETCH_418_CHECKPOINT_PATH)
        print("=== Done (only-danmaku) ===")
        return

    requester = MissevanRequester()
    missevan_ids: set[str] = set()
    manbo_ids: set[str] = set()
    missevan_danmaku_ids: set[str] = set()
    missevan_deferred_danmaku_ids: set[str] = set()
    missevan_danmaku_retry_ids: set[str] = set()
    manbo_danmaku_ids: set[str] = set()

    if resumed_from_checkpoint:
        print("=== Resuming detail collection from HTTP 418 checkpoint ===")
        saved_progress = checkpoint["progress"]
        missevan_progress = saved_progress["missevan"]
        manbo_progress = saved_progress["manbo"]
        missevan_targets = set(missevan_progress["target_ids"])
        manbo_targets = set(manbo_progress["target_ids"])
        missevan_pending = set(missevan_progress["pending_ids"])
        manbo_pending = set(manbo_progress["pending_ids"])
        missevan_danmaku_ids = set(missevan_progress["danmaku_ids"])
        missevan_deferred_danmaku_ids = set(missevan_progress["deferred_danmaku_ids"])
        retry_candidates = missevan_pending & missevan_danmaku_ids
        if "danmaku_retry_ids" in missevan_progress:
            missevan_danmaku_retry_ids = set(missevan_progress["danmaku_retry_ids"]) & retry_candidates
        else:
            # Older checkpoints did not record the stage. A paid count captured
            # during this run shows that the detail response was already usable.
            saved_dramas = store["missevan"]["dramas"]
            checkpoint_at = checkpoint.get("updated_at", "")
            for drama_id in retry_candidates:
                entry = saved_dramas.get(drama_id) or {}
                markers = entry.get("_metric_fetched_at")
                if entry.get("PaidEpisodesCount") is not None and isinstance(markers, dict) and was_fetched_for_snapshot(
                    store, markers.get("PaidEpisodesCount"), "", checkpoint_at,
                ):
                    missevan_danmaku_retry_ids.add(drama_id)
        manbo_danmaku_ids = set(manbo_progress["danmaku_ids"])
        missevan_to_update = set(missevan_pending)
        manbo_to_update = set(manbo_pending)
        for ids in (
            missevan_targets,
            missevan_pending,
            missevan_danmaku_ids,
            missevan_deferred_danmaku_ids,
            missevan_danmaku_retry_ids,
            missevan_to_update,
        ):
            ids.difference_update(archived_missevan_ids)
        for ids in (manbo_targets, manbo_pending, manbo_danmaku_ids, manbo_to_update):
            ids.difference_update(archived_manbo_ids)
        print(
            f"  checkpoint pending: missevan={len(missevan_pending)}/{len(missevan_targets)}, "
            f"manbo={len(manbo_pending)}/{len(manbo_targets)}"
        )
    else:
        # Phase 2: Fetch rank lists
        print("=== Phase 2: Fetching rank lists ===")
        if do_missevan and do_manbo:
            with ThreadPoolExecutor(max_workers=2) as executor:
                futures = {
                    executor.submit(fetch_missevan_ranks, requester, store): "missevan",
                    executor.submit(fetch_manbo_ranks, store): "manbo",
                }
                for future in as_completed(futures):
                    platform = futures[future]
                    if platform == "missevan":
                        missevan_ids, missevan_danmaku_ids, missevan_deferred_danmaku_ids = future.result()
                    else:
                        manbo_ids = future.result()
        else:
            if do_missevan:
                missevan_ids, missevan_danmaku_ids, missevan_deferred_danmaku_ids = fetch_missevan_ranks(
                    requester,
                    store,
                )
            if do_manbo:
                manbo_ids = fetch_manbo_ranks(store)

        ongoing_missevan_ids: set[str] = set()
        ongoing_manbo_ids: set[str] = set()
        if do_missevan:
            ongoing_missevan_ids = load_ongoing_drama_ids("missevan")
            rank_count = len(missevan_ids)
            missevan_ids = merge_rank_and_ongoing_ids(missevan_ids, ongoing_missevan_ids)
            missevan_danmaku_ids, missevan_deferred_danmaku_ids = classify_missevan_danmaku_ids(
                missevan_danmaku_ids,
                missevan_deferred_danmaku_ids,
                ongoing_missevan_ids,
            )
            apply_missevan_danmaku_not_required(store, missevan_deferred_danmaku_ids)
            print(
                f"  [missevan] drama IDs: rank={rank_count}, "
                f"ongoing={len(ongoing_missevan_ids)}, combined={len(missevan_ids)}"
            )
        if do_manbo:
            ongoing_manbo_ids = load_ongoing_drama_ids("manbo")
            rank_count = len(manbo_ids)
            manbo_ids = merge_rank_and_ongoing_ids(manbo_ids, ongoing_manbo_ids)
            manbo_danmaku_ids = merge_rank_and_ongoing_ids(collect_manbo_danmaku_target_ids(store), ongoing_manbo_ids)
            print(
                f"  [manbo] drama IDs: rank={rank_count}, "
                f"ongoing={len(ongoing_manbo_ids)}, combined={len(manbo_ids)}"
            )

        for ids in (missevan_ids, missevan_danmaku_ids, missevan_deferred_danmaku_ids):
            ids.difference_update(archived_missevan_ids)
        for ids in (manbo_ids, manbo_danmaku_ids):
            ids.difference_update(archived_manbo_ids)
        filter_archived_dramas(
            store,
            archived_by_platform=archived_by_platform,
        )

        save_json(RANKS_PATH, store)

        # Phase 3: Dedup & cache filter
        print("=== Phase 3: Dedup & cache filtering ===")
        missevan_dramas_existing = store["missevan"].get("dramas") or {}
        manbo_dramas_existing = store["manbo"].get("dramas") or {}

        missevan_to_update, missevan_skipped = select_missevan_detail_ids(
            missevan_ids,
            missevan_dramas_existing,
            missevan_danmaku_ids,
            force=args.force,
        )
        manbo_to_update, manbo_skipped = select_stale_ids(
            manbo_ids,
            manbo_dramas_existing,
            force=args.force,
        )
        missevan_targets = set(missevan_to_update)
        manbo_targets = set(manbo_to_update)
        missevan_pending = set(missevan_to_update)
        manbo_pending = set(manbo_to_update)
        print(f"  missevan: total={len(missevan_ids)}, skip={missevan_skipped}, update={len(missevan_to_update)}")
        print(f"  manbo:    total={len(manbo_ids)}, skip={manbo_skipped}, update={len(manbo_to_update)}")

    def current_checkpoint_progress() -> dict:
        return {
            "missevan": {
                "target_ids": sorted(missevan_targets),
                "pending_ids": sorted(missevan_pending),
                "danmaku_ids": sorted(missevan_danmaku_ids),
                "deferred_danmaku_ids": sorted(missevan_deferred_danmaku_ids),
                "danmaku_retry_ids": sorted(missevan_danmaku_retry_ids),
            },
            "manbo": {
                "target_ids": sorted(manbo_targets),
                "pending_ids": sorted(manbo_pending),
                "danmaku_ids": sorted(manbo_danmaku_ids),
            },
        }

    first_rate_limited_at = checkpoint.get("first_rate_limited_at") if checkpoint else None

    def persist_418_checkpoint() -> None:
        nonlocal first_rate_limited_at
        payload = build_418_checkpoint(
            store,
            current_checkpoint_progress(),
            invocation,
            resume_hours=args.resume_418_hours,
            first_rate_limited_at=first_rate_limited_at,
        )
        first_rate_limited_at = payload["first_rate_limited_at"]
        save_418_checkpoint_atomic(RANK_FETCH_418_CHECKPOINT_PATH, payload)
        print(
            f"  [checkpoint] saved HTTP 418 progress: "
            f"missevan_pending={len(missevan_pending)}, manbo_pending={len(manbo_pending)}, "
            f"expires_at={payload['expires_at']}"
        )

    def update_missevan_details() -> None:
        if not (do_missevan and missevan_to_update):
            return
        print(f"=== Phase 4: Missevan drama details ({len(missevan_to_update)}) ===")
        fetch_missevan_drama_details(
            requester, missevan_to_update, store,
            skip_danmaku=args.skip_danmaku,
            danmaku_ids=missevan_danmaku_ids,
            pending_ids=missevan_pending,
            danmaku_retry_ids=missevan_danmaku_retry_ids,
        )

    def update_manbo_details() -> None:
        if do_manbo and manbo_to_update:
            print(f"=== Phase 5: Manbo drama details ({len(manbo_to_update)}) ===")
            fetch_manbo_drama_details(
                manbo_to_update, store,
                skip_danmaku=args.skip_danmaku,
                danmaku_ids=manbo_danmaku_ids,
                pending_ids=manbo_pending,
            )

    rate_limit_error: RuntimeError | None = None
    if do_missevan and do_manbo:
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = {
                executor.submit(update_missevan_details): "missevan",
                executor.submit(update_manbo_details): "manbo",
            }
            for future in as_completed(futures):
                try:
                    future.result()
                except RuntimeError as exc:
                    if futures[future] == "missevan" and "HTTP_418" in str(exc):
                        first_rate_limited_at = first_rate_limited_at or now_iso()
                        rate_limit_error = exc
                        continue
                    raise
    else:
        try:
            update_missevan_details()
            update_manbo_details()
        except RuntimeError as exc:
            if do_missevan and "HTTP_418" in str(exc):
                first_rate_limited_at = first_rate_limited_at or now_iso()
                rate_limit_error = exc
            else:
                raise

    if do_missevan:
        # Detail refresh and --skip-danmaku may replace the marker; the final
        # published state must keep rank positions 31-50 terminal and non-null.
        apply_missevan_danmaku_not_required(store, missevan_deferred_danmaku_ids)

    if rate_limit_error is not None:
        save_json(RANKS_PATH, store)
        if args.resume_418_hours > 0:
            persist_418_checkpoint()
        raise rate_limit_error

    if resumed_from_checkpoint and (missevan_pending or manbo_pending):
        persist_418_checkpoint()
        raise RuntimeError(
            "HTTP 418 recovery remains incomplete: "
            f"missevan_pending={len(missevan_pending)}, manbo_pending={len(manbo_pending)}"
        )

    # A resumed run may finish details but fail during lookup or publishing. Save
    # the empty pending sets first so the next run retries only post-processing.
    if resumed_from_checkpoint:
        persist_418_checkpoint()

    # Phase 6: Upstash CV lookup
    print("=== Phase 6: Upstash CV lookup ===")
    filter_archived_dramas(store, archived_by_platform=archived_by_platform)
    try:
        lookup_cvs(store)
    except Exception as exc:
        print(f"  [upstash] WARN: CV lookup failed: {exc}")

    # Final save
    store["_meta"]["updated_at"] = now_iso()
    save_json(RANKS_PATH, store)

    # Upload to Upstash
    print("=== Uploading ranks to Upstash ===")
    upload_rank_outputs(
        store,
        active_platforms,
        archived_by_platform=archived_by_platform,
    )
    clear_418_checkpoint_after_publish(RANK_FETCH_418_CHECKPOINT_PATH)

    print("=== Done ===")


if __name__ == "__main__":
    main()
