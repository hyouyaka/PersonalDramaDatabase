from __future__ import annotations

from cv_identity import account_id, legacy_id

import json
import random
import re
import time
import unicodedata
import uuid
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

import requests


ROOT = Path(__file__).resolve().parent
SQLITE_PATH = ROOT / "DramasByCV.sqlite"
MERGED_PATH = ROOT / "DramasByCV_merged.xlsx"
MISSEVAN_INFO_PATH = ROOT / "missevan-drama-info.json"
MANBO_INFO_PATH = ROOT / "manbo-drama-info.json"
MISSEVAN_COUNTS_PATH = ROOT / "missevan-watch-counts.json"
MANBO_COUNTS_PATH = ROOT / "manbo-watch-counts.json"
COMBINED_CVID_MAP_PATH = ROOT / "missevan&manbo-cvid-map.json"
SERIES_INFO_PATH = ROOT / "drama-series-info.json"

MISSEVAN_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36",
    "Referer": "https://www.missevan.com/",
    "Accept": "application/json, text/plain, */*",
}
MANBO_HEADERS = {
    "User-Agent": "Mozilla/5.0",
    "Accept": "application/json, text/plain, */*",
}
BJ_TZ = timezone(timedelta(hours=8))

GENRE_BY_TYPE = {3: "全年龄", 4: "纯爱", 6: "言情"}
MISSEVAN_CATALOG_NAME_BY_ID = {89: "广播剧", 90: "广播剧", 93: "有声剧", 96: "有声漫"}
MANBO_CATALOG_NAME_BY_ID = {1: "广播剧", 5: "有声剧"}
MANBO_CATALOG_NAME_ALIASES = {"有声书": "有声剧"}
MANBO_COVER_FIELDS = ("coverPic", "largePic", "cover", "sharePicUrl")
UNKNOWN_MAIN_CV_MARKER = "主役未知"
UNKNOWN_MAIN_CV_DISPLAY = "暂无"
# Library/CV admission exclusions. A public ranking may still contain these
# IDs; hiding a ranked entry requires the separate RANK_EXCLUSIONS policy.
DRAMA_EXCLUSIONS = {
    "missevan": {
        "1598": "有你纵使海角天涯",
        "83940": "梅有烦恼事务所",
        "96614": "蛊真人",
        "47577": "浮沉",
        "85168": "苍岐",
        "93412": "天桥摆摊，客户竟是阎王",
        "93622": "ขังรักในกรงรัตติกาล",
        "96415": "轮回审判者【第1季】",
        "44577": "一步之遥",
        "88641": "纸飞机",
        "94604": "重创星纪元",
    },
    "manbo": {
        "1896908912553099327": "scc7000遥昇歌曲翻唱大合集",
        "2281413604869669104": "星未眠翻唱合集",
        "2004883617280426168": "审判系统：我手握敌人命门 · 第一季",
        "2243454310245466225": "阴司渡魂人 · 第二季",
        "2061950572864471138": "盛世婚赌：奈何boss太多情",
        "2158106588450128005": "阴司渡魂人 · 第一季",
    },
}


# Match the platform account as well as its name so renames cannot bypass
# admission checks. This policy does not hide official public rank entries.
MANBO_PRODUCER_BLOCKLIST = {"3509860831285": "新声社"}


def is_blocked_manbo_producer(data: dict) -> bool:
    """Inspect a dramaDetail/timeline drama's owner and explicit producer credits."""
    blocked_names = set(MANBO_PRODUCER_BLOCKLIST.values())

    def matches(account_id: object, name: object) -> bool:
        return (str(account_id or "").strip() in MANBO_PRODUCER_BLOCKLIST
                or str(name or "").strip() in blocked_names)

    owner = data.get("ownerResp") or {}
    if matches(data.get("ownerId") or owner.get("id"), owner.get("nickname")):
        return True
    for credit in data.get("cvRespList") or []:
        role = str(credit.get("originRole") or credit.get("role") or "")
        if "出品" not in role:
            continue
        account = credit.get("cvResp") or {}
        if matches(credit.get("platUid") or account.get("id"),
                   credit.get("cvNickname") or account.get("nickname")):
            return True
    return False


RANK_EXCLUSIONS = {
    "missevan": frozenset(),
    "manbo": frozenset(),
}


def excluded_drama_ids(platform: str) -> frozenset[str]:
    return frozenset(DRAMA_EXCLUSIONS[platform])


def is_excluded_drama(platform: str, drama_id: object) -> bool:
    return str(drama_id).strip() in DRAMA_EXCLUSIONS[platform]


def rank_excluded_drama_ids(platform: str) -> frozenset[str]:
    return frozenset(RANK_EXCLUSIONS[platform])


def is_rank_excluded_drama(platform: str, drama_id: object) -> bool:
    return str(drama_id).strip() in RANK_EXCLUSIONS[platform]


MANBO_CATALOG_OVERRIDES = {
    "奇洛李维斯回信": {"catalog": 5, "catalogName": "有声剧"},
}
MANBO_RECORD_FIELD_OVERRIDES = {
    "2241266599933771973": {
        "catalog": 5,
        "catalogName": "有声剧",
        "mainCvIds": [],
        "mainCvNicknames": [UNKNOWN_MAIN_CV_MARKER],
        "mainCvNames": [UNKNOWN_MAIN_CV_MARKER],
        "mainCvRoleNames": [],
    },
    "2274226385121706088": {
        "catalog": 5,
        "catalogName": "有声剧",
    },
}


def apply_manbo_record_field_overrides(record: dict) -> dict:
    override = MANBO_RECORD_FIELD_OVERRIDES.get(str(record.get("dramaId") or "").strip())
    return {**record, **deepcopy(override)} if override else record


CATALOG_SUFFIX_BY_NAME = {
    "广播剧": "广播剧",
    "有声剧": "有声剧",
    "有声漫": "有声漫",
}
EPISODE_NUMBER_PATTERN = r"[0-9零一二两三四五六七八九十百千万壹贰叁肆伍陆柒捌玖拾佰仟]+"
EPISODE_PATTERNS = [
    re.compile(rf"第\s*{EPISODE_NUMBER_PATTERN}\s*[集话期章节卷杯单篇回]", re.I | re.U),
    re.compile(r"(?:^|\s)ep\.?\s*[0-9]+", re.I | re.U),
    re.compile(r"(?:^|\s)e[0-9]{{1,3}}(?:\D|$)", re.I | re.U),
    re.compile(r"episode\s*[0-9]+", re.I | re.U),
    re.compile(r"s\s*[0-9]{1,2}\s*e\s*0*1(?:\D|$)", re.I | re.U),
    re.compile(r"^0*1\b", re.I | re.U),
    re.compile(r"^0*1[·.、\s\-_:：](?:\D|$)", re.I | re.U),
    re.compile(r"0*1\s*集(?:\D|$)", re.I | re.U),
    re.compile(r"(?:^|[\s:：\-_.·])0*1(?:\D|$)", re.I | re.U),
    re.compile(r"[A-Za-z\u4e00-\u9fff》」』】）)]\s*0*1(?:\D|$)", re.I | re.U),
    re.compile(rf"[（(＜<【\[]\s*(?:1|0*1|一)\s*[）)＞>】\]]", re.I | re.U),
    re.compile(r"(?:上集)(?:\D|$)", re.I | re.U),
]
FIRST_EPISODE_PATTERNS = [
    re.compile(r"第\s*(?:0*1|一|壹)\s*[集话期章节卷杯单篇回]", re.I | re.U),
    re.compile(r"(?:^|\s)ep\.?\s*0*1(?:\D|$)", re.I | re.U),
    re.compile(r"(?:^|\s)e\s*0*1(?:\D|$)", re.I | re.U),
    re.compile(r"episode\s*0*1(?:\D|$)", re.I | re.U),
    re.compile(r"s\s*[0-9]{1,2}\s*e\s*0*1(?:\D|$)", re.I | re.U),
    re.compile(r"^0*1(?:\b|[·.、\s\-_:：])", re.I | re.U),
    re.compile(r"0*1\s*集(?:\D|$)", re.I | re.U),
    re.compile(r"(?:上集)(?:\D|$)", re.I | re.U),
]
NARRATOR_ROLES = {"旁白", "报幕"}
NON_MAIN_EPISODE_KEYWORDS = (
    "预告",
    "先导",
    "预热",
    "定档",
    "声展",
    "角色id",
    "倒计时",
    "番外",
    "花絮",
    "采访",
    "前采",
    "后采",
    "小剧场",
    "幕后",
    "企划",
    "福利",
    "生日",
    "生辰",
    "回顾",
    "视角",
    "七天乐",
    "主题曲",
    "插曲",
    "伴奏",
    "翻唱",
    "报幕",
)
NON_MAIN_EPISODE_LATIN_PATTERN = re.compile(r"(?:^|[^a-z0-9])(?:pv|kv|op|ed|ft|reaction)(?:[^a-z0-9]|$)", re.I)


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def load_json(path: Path, default):
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def save_json(path: Path, data) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _missevan_node_sort_key(node: dict) -> tuple[int, str]:
    drama_id = normalize(node.get("dramaId"))
    try:
        return int(drama_id), drama_id
    except ValueError:
        return 10**18, drama_id


def _missevan_node_signature(node: dict, *, ignore_create_time: bool = False) -> str:
    payload = deepcopy(node)
    if ignore_create_time:
        payload.pop("createTime", None)
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _missevan_node_score(node: dict) -> int:
    def score_value(value) -> int:
        if isinstance(value, dict):
            return sum(score_value(item) for item in value.values())
        if isinstance(value, list):
            return len(value) + sum(score_value(item) for item in value)
        return 0 if value in (None, "") else 1

    return score_value(node)


def _earliest_month(values: list[object]) -> str:
    months = [normalize(value) for value in values if normalize(value)]
    return min(months) if months else ""


def iter_missevan_nodes(store: dict):
    for outer_key in sorted(store, key=lambda value: normalize(value)):
        value = store.get(outer_key) or {}
        if not isinstance(value, dict):
            continue
        if "dramaId" in value:
            yield str(outer_key), "season1", value
            continue
        for season_key in sorted(value, key=lambda item: normalize(item)):
            node = value.get(season_key) or {}
            if isinstance(node, dict):
                yield str(outer_key), str(season_key), node


def remove_missevan_node(store: dict, outer_key: str, season_key: str) -> None:
    value = store.get(outer_key) or {}
    if isinstance(value, dict) and "dramaId" in value:
        store.pop(outer_key, None)
        return

    if isinstance(value, dict):
        value.pop(season_key, None)
        if value:
            store[outer_key] = value
        else:
            store.pop(outer_key, None)


def flatten_missevan_store(store: dict) -> tuple[dict[str, dict], list[str]]:
    indexed: dict[str, dict] = {}
    conflicts: list[str] = []
    conflict_seen: set[str] = set()

    def remember_conflict(drama_id: str) -> None:
        if drama_id not in conflict_seen:
            conflict_seen.add(drama_id)
            conflicts.append(drama_id)

    for _outer_key, _season_key, node in iter_missevan_nodes(store or {}):
        drama_id = normalize(node.get("dramaId"))
        if not drama_id:
            continue
        candidate = deepcopy(node)
        existing = indexed.get(drama_id)
        if existing is None:
            indexed[drama_id] = candidate
            continue
        if _missevan_node_signature(existing) == _missevan_node_signature(candidate):
            continue
        if _missevan_node_signature(existing, ignore_create_time=True) == _missevan_node_signature(candidate, ignore_create_time=True):
            create_time = _earliest_month([existing.get("createTime"), candidate.get("createTime")])
            if create_time:
                existing["createTime"] = create_time
            continue
        remember_conflict(drama_id)
        existing_score = _missevan_node_score(existing)
        candidate_score = _missevan_node_score(candidate)
        if candidate_score > existing_score:
            indexed[drama_id] = candidate

    return {
        drama_id: indexed[drama_id]
        for drama_id in sorted(indexed, key=lambda key: _missevan_node_sort_key(indexed[key]))
    }, conflicts


def finalize_missevan_store(store: dict) -> tuple[dict[str, dict], list[str]]:
    records: list[dict] = []
    for _outer_key, _season_key, node in iter_missevan_nodes(store or {}):
        if not isinstance(node, dict):
            continue
        catalog = node.get("catalog")
        records.append(
            {
                "title": normalize(node.get("title")),
                "catalog": catalog,
                "catalogName": MISSEVAN_CATALOG_NAME_BY_ID.get(int(catalog)) if catalog not in (None, "") else "",
                "node": node,
            }
        )
    finalize_series_titles(records, title_key="title", catalog_key="catalog", catalog_name_key="catalogName", output_key="seriesTitle")
    for item in records:
        item["node"]["seriesTitle"] = item["seriesTitle"]
    return flatten_missevan_store({str(idx): {"season1": item["node"]} for idx, item in enumerate(records)})


def save_missevan_store(path: Path, store: dict) -> list[str]:
    flat_store, conflicts = finalize_missevan_store(store)
    save_json(path, flat_store)
    return conflicts


def load_cache(path: Path) -> dict:
    data = load_json(path, {"_meta": {"updated_at": None}, "counts": {}})
    if not isinstance(data, dict):
        data = {"_meta": {"updated_at": None}, "counts": {}}
    data.setdefault("_meta", {"updated_at": None})
    data.setdefault("counts", {})
    return data


def pending_watchcount_dir(path: Path) -> Path:
    return path.with_suffix(".pending")


def save_cache(path: Path, cache: dict, *, pending_observations: dict[str, dict] | None = None) -> None:
    if pending_observations:
        directory = pending_watchcount_dir(path)
        directory.mkdir(exist_ok=True)
        destination = directory / f"{uuid.uuid4().hex}.json"
        temporary = destination.with_suffix(".tmp")
        save_json(temporary, pending_observations)
        temporary.replace(destination)
        pending_observations.clear()
    cache.setdefault("_meta", {})
    cache["_meta"]["updated_at"] = utc_now()
    save_json(path, cache)


def normalize(value: object) -> str:
    if value is None:
        return ""
    return " ".join(str(value).split()).strip()


def is_numeric_drama_id(value: object) -> bool:
    text = normalize(value)
    return bool(text) and text.isascii() and text.isdigit()


def is_target_catalog(platform: str, catalog: object) -> bool:
    if catalog in (None, ""):
        return False
    try:
        numeric_catalog = int(catalog)
    except (TypeError, ValueError):
        return False
    if platform == "missevan":
        return numeric_catalog in MISSEVAN_CATALOG_NAME_BY_ID
    if platform == "manbo":
        return numeric_catalog in MANBO_CATALOG_NAME_BY_ID
    raise ValueError(f"Unsupported platform: {platform}")


def normalize_match(value: object) -> str:
    return re.sub(r"\s+", "", normalize(value)).casefold()


def is_unknown_main_cv(value: object) -> bool:
    return normalize_match(value) == normalize_match(UNKNOWN_MAIN_CV_MARKER)


def main_cv_display_name(value: object) -> str:
    return UNKNOWN_MAIN_CV_DISPLAY if is_unknown_main_cv(value) else normalize(value)


def missevan_has_unknown_main_cv(node: dict | None) -> bool:
    if not isinstance(node, dict):
        return False
    candidates = list(node.get("fallbackCvNames") or [])
    cvnames = node.get("cvnames")
    if isinstance(cvnames, dict):
        candidates.extend(cvnames.values())
    return any(is_unknown_main_cv(value) for value in candidates)


def manbo_has_unknown_main_cv(record: dict | None) -> bool:
    if not isinstance(record, dict):
        return False
    candidates = [
        *(record.get("mainCvNames") or []),
        *(record.get("mainCvNicknames") or []),
    ]
    return any(is_unknown_main_cv(value) for value in candidates)


def manbo_main_cv_display_names(record: dict | None) -> list[str]:
    if not isinstance(record, dict):
        return []
    if manbo_has_unknown_main_cv(record):
        return [UNKNOWN_MAIN_CV_DISPLAY]
    names = record.get("mainCvNames") or []
    nicknames = record.get("mainCvNicknames") or []
    count = max(len(names), len(nicknames))
    resolved: list[str] = []
    for index in range(count):
        name = normalize(names[index]) if index < len(names) else ""
        if not name and index < len(nicknames):
            name = normalize(nicknames[index])
        if name:
            resolved.append(name)
    return resolved


def manbo_main_cv_entries(record: dict, *, preserve_ids: bool = False) -> list[dict]:
    """Keep aligned name-only leads without inventing a Manbo account ID."""
    if manbo_has_unknown_main_cv(record):
        return []
    ids = record.get("mainCvIds") or []
    names = record.get("mainCvNames") or []
    nicknames = record.get("mainCvNicknames") or []
    roles = record.get("mainCvRoleNames") or []
    missevan_ids = record.get("mainCvMissevanIds") or []
    entries = []
    for index in range(max(len(ids), len(names), len(nicknames))):
        cv_id = (account_id(ids[index]) if preserve_ids else legacy_id(ids[index])) if index < len(ids) else None
        name = normalize(names[index]) if index < len(names) else ""
        nickname = normalize(nicknames[index]) if index < len(nicknames) else ""
        if not (name or nickname or cv_id):
            continue
        entries.append({
            "cv_id": cv_id or None,
            "display_name": name or nickname,
            "nickname": nickname or name,
            "role_name": normalize(roles[index]) if index < len(roles) else "",
            "missevan_cv_id": ((account_id(missevan_ids[index]) if preserve_ids else legacy_id(missevan_ids[index])) or None) if index < len(missevan_ids) else None,
        })
    return entries


def normalize_text_for_match(value: object) -> str:
    text = unicodedata.normalize("NFKC", normalize(value))
    return re.sub(r"\s+", " ", text).strip()


def split_csv(value: object) -> list[str]:
    text = normalize(value)
    if not text:
        return []
    out: list[str] = []
    for part in text.split(","):
        item = part.strip()
        if item and item not in out:
            out.append(item)
    return out


def safe_int(value: object, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def missevan_main_cv_entries(node: dict, *, preserve_ids: bool = False) -> list[dict]:
    """Return numeric and name-only Missevan main CVs in display order."""
    if missevan_has_unknown_main_cv(node):
        return [
            {
                "cv_id": None,
                "display_name": UNKNOWN_MAIN_CV_DISPLAY,
                "role_name": "",
                "name_only": True,
                "unknown": True,
            }
        ]
    cvnames = node.get("cvnames") or {}
    cvroles = node.get("cvroles") or {}
    entries: list[dict] = []
    seen_ids: set[int] = set()
    seen_names: set[str] = set()

    for raw_cv_id in node.get("maincvs") or []:
        try:
            cv_id = account_id(raw_cv_id) if preserve_ids else legacy_id(raw_cv_id)
        except (TypeError, ValueError):
            continue
        if not cv_id or cv_id in seen_ids:
            continue
        seen_ids.add(cv_id)
        display_name = normalize(cvnames.get(str(raw_cv_id)) or cvnames.get(str(cv_id)))
        unknown = is_unknown_main_cv(display_name)
        if unknown:
            display_name = UNKNOWN_MAIN_CV_DISPLAY
        name_key = normalize_match(display_name)
        if name_key:
            seen_names.add(name_key)
        entries.append(
            {
                "cv_id": None if unknown else cv_id,
                "display_name": display_name,
                "role_name": normalize(cvroles.get(str(raw_cv_id)) or cvroles.get(str(cv_id))),
                "name_only": unknown,
                "unknown": unknown,
            }
        )

    fallback_roles = node.get("fallbackCvRoles") or {}
    for raw_name in node.get("fallbackCvNames") or []:
        unknown = is_unknown_main_cv(raw_name)
        display_name = main_cv_display_name(raw_name)
        name_key = normalize_match(display_name)
        if not display_name or name_key in seen_names:
            continue
        seen_names.add(name_key)
        entries.append(
            {
                "cv_id": None,
                "display_name": display_name,
                "role_name": normalize(fallback_roles.get(raw_name) or fallback_roles.get(display_name)),
                "name_only": True,
                "unknown": unknown,
            }
        )
    return entries


def replace_missevan_main_cv_ids(store: dict, replacements: dict[int, int]) -> set[str]:
    normalized_replacements = {legacy_id(old): legacy_id(new) for old, new in replacements.items() if account_id(old) != account_id(new)}
    affected_drama_ids: set[str] = set()
    if not normalized_replacements:
        return affected_drama_ids

    for _title, _season, node in iter_missevan_nodes(store or {}):
        original_ids = node.get("maincvs") or []
        next_ids: list[int] = []
        changed = False
        cvnames = dict(node.get("cvnames") or {})
        cvroles = dict(node.get("cvroles") or {})
        for raw_id in original_ids:
            try:
                old_id = legacy_id(raw_id)
            except (TypeError, ValueError):
                continue
            new_id = normalized_replacements.get(old_id, old_id)
            changed = changed or new_id != old_id
            if new_id not in next_ids:
                next_ids.append(new_id)
            if new_id != old_id:
                old_key = str(old_id)
                new_key = str(new_id)
                old_name = cvnames.pop(old_key, None)
                old_role = cvroles.pop(old_key, None)
                if old_name and not cvnames.get(new_key):
                    cvnames[new_key] = old_name
                if old_role and not cvroles.get(new_key):
                    cvroles[new_key] = old_role
        if not changed:
            continue
        node["maincvs"] = next_ids
        node["cvnames"] = cvnames
        node["cvroles"] = cvroles
        drama_id = normalize(node.get("dramaId"))
        if drama_id:
            affected_drama_ids.add(drama_id)
    return affected_drama_ids


def replace_manbo_main_cv_ids(store: dict, replacements: dict[int, int], *, cv_name_map: dict[int, str] | None = None) -> set[str]:
    """Migrate all references while keeping lead names, roles and cross-platform IDs aligned."""
    affected: set[str] = set()
    for record in store.get("records") or []:
        original = manbo_main_cv_entries(record)
        if not any(entry["cv_id"] in replacements and replacements[entry["cv_id"]] != entry["cv_id"] for entry in original):
            continue
        entries: list[dict] = []
        by_id: dict[int, dict] = {}
        for entry in original:
            cv_id = replacements.get(entry["cv_id"], entry["cv_id"])
            entry["cv_id"] = cv_id
            if cv_id is not None and (cv_name_map or {}).get(cv_id):
                entry["display_name"] = cv_name_map[cv_id]
            if cv_id is not None and cv_id in by_id:
                previous = by_id[cv_id]
                previous["role_name"] = " / ".join(dict.fromkeys(filter(None, [previous["role_name"], entry["role_name"]])))
                if previous["missevan_cv_id"] is None:
                    previous["missevan_cv_id"] = entry["missevan_cv_id"]
                continue
            entries.append(entry)
            if cv_id is not None:
                by_id[cv_id] = entry
        record["mainCvIds"] = [entry["cv_id"] for entry in entries]
        record["mainCvNames"] = [entry["display_name"] for entry in entries]
        record["mainCvNicknames"] = [entry["nickname"] for entry in entries]
        record["mainCvRoleNames"] = [entry["role_name"] for entry in entries]
        if "mainCvMissevanIds" in record:
            record["mainCvMissevanIds"] = [entry["missevan_cv_id"] for entry in entries]
        affected.add(str(record["dramaId"]))
    return affected


def to_beijing_month(ts: int | float | None, *, milliseconds: bool = False) -> str:
    if ts in (None, "", 0):
        return ""
    value = float(ts)
    if milliseconds:
        value /= 1000.0
    dt = datetime.fromtimestamp(value, tz=timezone.utc).astimezone(BJ_TZ)
    return dt.strftime("%Y.%m")


def clean_role_name(value: object) -> str:
    text = normalize_text_for_match(value)
    text = re.sub(r"^(?:饰[:：]\s*|cv[:：]\s*)", "", text, flags=re.I)
    parts = re.split(r"\s*[\/／|｜]+\s*", text)
    kept: list[str] = []
    for part in parts:
        token = normalize(part)
        token = re.sub(r"\s+", "", token)
        if not token:
            continue
        if token in NARRATOR_ROLES:
            continue
        kept.append(token)
    if kept:
        return " / ".join(kept)

    compact = re.sub(r"\s+", "", text)
    if compact in NARRATOR_ROLES:
        return compact
    return normalize(text)


def checked_missevan_info(payload: object, drama_id: str, *, sound_id: str = "") -> dict:
    info = payload.get("info") if isinstance(payload, dict) else None
    drama = info.get("drama") if isinstance(info, dict) else None
    returned_id = normalize(drama.get("id")) if isinstance(drama, dict) else ""
    if not returned_id or returned_id != normalize(drama_id):
        source = f"sound_id={sound_id}" if sound_id else "getdrama"
        raise RuntimeError(
            f"[猫耳] ResponseDramaMismatch: expected dramaId={drama_id}, "
            f"returned dramaId={returned_id or '<missing>'} ({source})"
        )
    return info


def missevan_view_count(drama: dict) -> int | None:
    value = normalize(drama.get("view_count"))
    return int(value) if is_numeric_drama_id(value) else None


def iter_missevan_fallback_infos(
    requester: MissevanRequester, drama_id: str, node: dict, *, reason: str,
) -> Iterable[dict]:
    title = normalize(node.get("title"))
    print(f"[猫耳] 通过 dramaId 查询播放量失败 ID={drama_id} title={title} reason={reason}")
    sound_ids = node.get("soundIds")
    if not isinstance(sound_ids, list) or not sound_ids:
        return
    eligible_ids = load_json(MISSEVAN_INFO_PATH.with_name("missevan-watchcount-fallback-ids.json"), [])
    if not is_numeric_drama_id(drama_id) or int(drama_id) not in eligible_ids:
        return
    for value in sound_ids[:3]:
        sound_id = normalize(value)
        if not is_numeric_drama_id(sound_id):
            continue
        try:
            payload = requester.request_json(
                f"https://www.missevan.com/dramaapi/getdramabysound?sound_id={sound_id}"
            )
            info = checked_missevan_info(payload, drama_id, sound_id=sound_id)
            count = missevan_view_count(info["drama"])
        except (requests.RequestException, RuntimeError, ValueError) as exc:
            if "HTTP_418" in str(exc):
                raise
            print(f"[猫耳] soundId 查询播放量失败 ID={drama_id} soundId={sound_id} error={exc}")
            continue
        if count is not None:
            print(f"[猫耳] soundId 查询播放量成功 ID={drama_id} soundId={sound_id} view_count={count}")
        else:
            print(f"[猫耳] soundId 未返回有效播放量 ID={drama_id} soundId={sound_id}")
        yield info


def fetch_missevan_fallback_view_count(
    requester: MissevanRequester, drama_id: str, node: dict, *, reason: str,
) -> int | None:
    for info in iter_missevan_fallback_infos(requester, drama_id, node, reason=reason):
        count = missevan_view_count(info["drama"])
        if count is not None:
            return count
    return None


def first_sound_id(info: dict) -> str:
    episodes = (info.get("episodes") or {}).get("episode") or []
    for ep in episodes:
        sound_id = str(ep.get("sound_id") or "").strip()
        if sound_id:
            return sound_id
    return ""


def preview_sound_id(info: dict) -> str:
    sound_ids = preview_sound_ids(info)
    return sound_ids[0] if sound_ids else ""


def is_missevan_preview_title(title: object) -> bool:
    text = normalize(title)
    lowered = text.casefold()
    return any(keyword in text for keyword in ("预告", "先导")) or any(
        keyword in lowered for keyword in ("preview", "pv", "kv")
    )


def preview_sound_ids(info: dict) -> list[str]:
    out: list[str] = []
    episodes = (info.get("episodes") or {}).get("episode") or []
    for ep in episodes:
        title = normalize(ep.get("soundstr") or ep.get("name") or ep.get("title"))
        sound_id = str(ep.get("sound_id") or "").strip()
        if not sound_id:
            continue
        if is_missevan_preview_title(title) and sound_id not in out:
            out.append(sound_id)
    return out


def first_main_episode_sound_id(info: dict) -> str:
    episodes = (info.get("episodes") or {}).get("episode") or []
    for ep in episodes:
        title = ep.get("soundstr") or ep.get("name") or ep.get("title")
        sound_id = str(ep.get("sound_id") or "").strip()
        if sound_id and match_main_episode(title):
            return sound_id
    return ""


def preferred_sound_id(info: dict) -> tuple[str, bool]:
    preview_id = preview_sound_id(info)
    if preview_id:
        return preview_id, True
    return first_sound_id(info), False


def all_sound_ids(info: dict) -> list[str]:
    groups = info.get("episodes")
    episodes = groups.get("episode") if isinstance(groups, dict) else None
    if not isinstance(episodes, list):
        return []
    out: list[str] = []
    for ep in episodes:
        if not isinstance(ep, dict):
            continue
        sound_id = str(ep.get("sound_id") or "").strip()
        if sound_id and sound_id not in out:
            out.append(sound_id)
    return out


def _missevan_episode_payment_status(episode: dict) -> bool | None:
    raw_price = episode.get("price")
    if raw_price in (None, ""):
        price = 0
    elif type(raw_price) in (int, float) and 0 <= raw_price < float("inf"):
        price = raw_price
    elif isinstance(raw_price, str) and is_numeric_drama_id(raw_price):
        price = int(raw_price)
    else:
        return None
    need_pay = episode.get("need_pay")
    if need_pay in (1, "1") or price > 0:
        return True
    if need_pay in (0, "0"):
        return False
    return None


def missevan_sound_id(value: object) -> str:
    if type(value) not in (int, str) or not is_numeric_drama_id(value):
        return ""
    return str(value).strip().lstrip("0")


def missevan_paid_sound_ids(episodes: object) -> list[str] | None:
    if not isinstance(episodes, list):
        return None
    paid_sounds: list[str] = []
    for episode in episodes:
        if not isinstance(episode, dict):
            return None
        sound_id = missevan_sound_id(episode.get("sound_id"))
        if not sound_id:
            return None
        is_paid = _missevan_episode_payment_status(episode)
        if is_paid is None:
            return None
        if is_paid:
            paid_sounds.append(sound_id)
    return list(dict.fromkeys(paid_sounds))


def extract_label_names(category_labels: Iterable[dict]) -> list[str]:
    out: list[str] = []
    for item in category_labels or []:
        name = normalize(item.get("name"))
        if name and name not in out:
            out.append(name)
    return out


def infer_type_from_labels(category_labels: Iterable[dict]) -> int:
    labels = set(extract_label_names(category_labels))
    if "纯爱" in labels:
        return 4
    if "言情" in labels:
        return 6
    if "全年龄" in labels:
        return 3
    return 3


def is_narrator_role(role_name: object) -> bool:
    return clean_role_name(role_name) in NARRATOR_ROLES


def build_missevan_cv_entries(info: dict) -> list[dict]:
    entries: list[dict] = []
    for idx, item in enumerate(info.get("cvs") or []):
        cv_info = item.get("cv_info") or {}
        cv_id = cv_info.get("id")
        if cv_id in (None, ""):
            continue
        entries.append(
            {
                "index": idx,
                "cv_id": int(cv_id),
                "display_name": normalize(cv_info.get("name")),
                "role_name": clean_role_name(item.get("character")),
                "raw_role_name": normalize(item.get("character")),
            }
        )
    return entries


def build_missevan_main_cv_entries(info: dict) -> list[dict]:
    entries: list[dict] = []
    for idx, item in enumerate(info.get("cvs") or []):
        cv_info = item.get("cv_info") or {}
        is_main = safe_int(cv_info.get("main")) == 1 or safe_int(item.get("main")) == 1
        if not is_main:
            continue
        cv_id = cv_info.get("id")
        if cv_id in (None, ""):
            continue
        entries.append(
            {
                "index": idx,
                "cv_id": int(cv_id),
                "display_name": normalize(cv_info.get("name")),
                "role_name": clean_role_name(item.get("character")),
                "raw_role_name": normalize(item.get("character")),
            }
        )
    return entries


def build_manbo_cv_entries(payload: dict) -> list[dict]:
    entries: list[dict] = []
    for idx, item in enumerate(payload.get("cvRespList") or []):
        if not isinstance(item, dict):
            continue
        if safe_int(item.get("dramaRoleType")) != 2:
            continue
        cv_resp = item.get("cvResp") or {}
        if not isinstance(cv_resp, dict):
            cv_resp = {}
        cv_id = cv_resp.get("id")
        if cv_id in (None, ""):
            cv_id = item.get("platUid")
        if cv_id in (None, ""):
            cv_id = item.get("cvId")
        if cv_id in (None, ""):
            continue
        cv_id = safe_int(cv_id)
        if cv_id <= 0:
            continue
        entries.append(
            {
                "index": idx,
                "cv_id": cv_id,
                "display_name": normalize(item.get("cvNickname") or cv_resp.get("nickname")),
                "role_name": clean_role_name(item.get("role")),
                "raw_role_name": normalize(item.get("role")),
            }
        )
    return entries


def select_main_cv_entries(entries: list[dict], drama_type: int) -> list[dict]:
    limit = 4 if int(drama_type or 0) == 3 else 2
    if limit == 4:
        return entries[:4]

    selected: list[dict] = []
    for entry in entries:
        if is_narrator_role(entry.get("role_name")):
            continue
        selected.append(entry)
        if len(selected) >= limit:
            return selected

    for entry in entries:
        if entry not in selected:
            selected.append(entry)
            if len(selected) >= limit:
                break
    return selected[:limit]


def is_non_main_episode_title(title: object) -> bool:
    text = normalize_text_for_match(title)
    if not text:
        return True
    lowered = text.casefold()
    if any(keyword in lowered for keyword in NON_MAIN_EPISODE_KEYWORDS):
        return True
    return bool(NON_MAIN_EPISODE_LATIN_PATTERN.search(lowered))


def match_main_episode(title: object) -> bool:
    text = normalize_text_for_match(title)
    if not text or is_non_main_episode_title(text):
        return False
    return any(pattern.search(text) for pattern in EPISODE_PATTERNS)


def match_first_episode(title: object) -> bool:
    text = normalize_text_for_match(title)
    if not text or is_non_main_episode_title(text):
        return False
    return any(pattern.search(text) for pattern in FIRST_EPISODE_PATTERNS)


def pick_first_episode_month(entries: list[dict], *, title_key: str, time_key: str, milliseconds: bool) -> str:
    explicit_candidates: list[tuple[int, float, int, str]] = []
    inferred_candidates: list[tuple[int, float, int, str]] = []
    for idx, item in enumerate(entries):
        title = item.get(title_key)
        order_value = safe_int(item.get("order"), 0) or safe_int(item.get("setNo"), 0) or idx + 1
        timestamp_value = float(item.get(time_key) or 0)
        month = to_beijing_month(timestamp_value, milliseconds=milliseconds)
        if not month:
            continue
        if match_first_episode(title):
            explicit_candidates.append((order_value, timestamp_value, idx, month))
            continue
        if not is_non_main_episode_title(title):
            inferred_candidates.append((order_value, timestamp_value, idx, month))
    candidates = explicit_candidates or inferred_candidates
    if not candidates:
        return ""
    candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    return candidates[0][3]


def strip_catalog_suffix(title: object) -> str:
    text = normalize(title)
    if not text:
        return ""
    patterns = [
        r"（广播剧）$",
        r"（有声剧）$",
        r"（有声书）$",
        r"（有声漫）$",
        r"广播剧$",
        r"有声剧$",
        r"有声书$",
        r"有声漫$",
    ]
    for pattern in patterns:
        updated = re.sub(pattern, "", text)
        if updated != text:
            return normalize(updated)
    return text


def append_catalog_suffix(base_title: str, catalog_name: str) -> str:
    suffix = CATALOG_SUFFIX_BY_NAME.get(normalize(catalog_name))
    if not suffix:
        return normalize(base_title)
    base = normalize(base_title)
    if not base:
        return ""
    if base.endswith(f"（{suffix}）") or base.endswith(suffix):
        return base
    return f"{base}（{suffix}）"


def finalize_series_titles(records: list[dict], *, title_key: str, catalog_key: str, catalog_name_key: str, output_key: str) -> None:
    collision_map: dict[str, set[int]] = {}
    for record in records:
        base_title = strip_catalog_suffix(record.get(title_key))
        catalog = record.get(catalog_key)
        if not base_title or catalog in (None, ""):
            continue
        collision_map.setdefault(normalize_match(base_title), set()).add(int(catalog))

    for record in records:
        raw_title = normalize(record.get(title_key))
        base_title = strip_catalog_suffix(raw_title)
        catalog = record.get(catalog_key)
        catalog_name = normalize(record.get(catalog_name_key))
        final_title = raw_title
        catalog_set = collision_map.get(normalize_match(base_title), set())
        if len(catalog_set) > 1:
            if catalog_name == "广播剧" or safe_int(catalog) in (1, 89):
                final_title = base_title
            else:
                final_title = append_catalog_suffix(base_title, catalog_name)
        record[output_key] = normalize(final_title)


class MissevanRequester:
    # Retry temporary transport/server failures here, separately from the
    # caller's 403 archive checks. All retries share the same bounded budget.
    RETRYABLE_HTTP_STATUSES = frozenset({408, 429, 500, 502, 503, 504})

    def __init__(self, *, base_delay: float = 2.6, jitter: float = 1.2, max_retries: int = 3) -> None:
        self.base_delay = base_delay
        self.jitter = jitter
        self.max_retries = max_retries
        self.request_count = 0
        self.last_backoff_seconds = 0.0

    def request_json(self, url: str) -> dict:
        attempt = 0
        while True:
            time.sleep(self.base_delay + random.random() * self.jitter)
            self.request_count += 1
            try:
                response = requests.get(url, headers=MISSEVAN_HEADERS, timeout=30)
                if response.status_code in self.RETRYABLE_HTTP_STATUSES:
                    response.raise_for_status()
            except requests.RequestException as exc:
                attempt += 1
                if attempt > self.max_retries:
                    raise
                backoff = min(120.0, 12.0 * (2 ** (attempt - 1)) + random.random() * 5.0)
                self.last_backoff_seconds = backoff
                print(
                    f"[猫耳] {type(exc).__name__}: {exc}; "
                    f"{backoff:.1f}秒后重试 ({attempt}/{self.max_retries})"
                )
                time.sleep(backoff)
                continue
            if response.status_code != 418:
                response.raise_for_status()
                self.last_backoff_seconds = 0.0
                return response.json()
            attempt += 1
            if attempt > self.max_retries:
                raise RuntimeError("HTTP_418")
            backoff = min(120.0, 12.0 * (2 ** (attempt - 1)) + random.random() * 5.0)
            self.last_backoff_seconds = backoff
            time.sleep(backoff)


def request_manbo_json(url: str) -> dict:
    response = requests.get(url, headers=MANBO_HEADERS, timeout=30)
    response.raise_for_status()
    return response.json()
