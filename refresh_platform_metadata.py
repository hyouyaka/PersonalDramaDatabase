from __future__ import annotations

from cv_identity import legacy_id

import html
import re
import sqlite3
import unicodedata
from copy import deepcopy
from dataclasses import dataclass
from urllib.parse import quote

from clean_manbo_pricing import MANBO_PRICING_EXCLUSIONS, classify_manbo_pricing
from archive_manager import ARCHIVE_ENABLED, ARCHIVE_RETRY_DELAYS, apply_local_archive_candidates
from cvid_map_tools import (
    ensure_generated_missevan_cv_entry,
    ensure_generated_manbo_cv_entry,
    ensure_name_only_cv_entry,
    has_conflicting_manbo_cvid,
    is_virtual_missevan_cvid as is_generated_missevan_cvid,
    is_virtual_manbo_cvid as is_generated_manbo_cvid,
    load_combined_map,
    save_combined_map,
    update_combined_cvid_map,
)
from platform_sync import (
    GENRE_BY_TYPE,
    MANBO_CATALOG_NAME_ALIASES,
    MANBO_CATALOG_NAME_BY_ID,
    MANBO_CATALOG_OVERRIDES,
    MANBO_COVER_FIELDS,
    MANBO_COUNTS_PATH,
    MANBO_INFO_PATH,
    MERGED_PATH,
    MISSEVAN_CATALOG_NAME_BY_ID,
    MISSEVAN_COUNTS_PATH,
    MISSEVAN_INFO_PATH,
    NARRATOR_ROLES,
    SQLITE_PATH,
    UNKNOWN_MAIN_CV_MARKER,
    all_sound_ids,
    apply_manbo_record_field_overrides,
    build_manbo_cv_entries,
    build_missevan_main_cv_entries,
    build_missevan_cv_entries,
    checked_missevan_info,
    clean_role_name,
    fetch_missevan_fallback_view_count,
    finalize_series_titles,
    first_main_episode_sound_id,
    infer_type_from_labels,
    is_numeric_drama_id,
    is_excluded_drama,
    is_blocked_manbo_producer,
    is_missevan_preview_title,
    match_first_episode,
    is_target_catalog,
    iter_missevan_nodes,
    load_cache,
    load_json,
    missevan_view_count,
    missevan_main_cv_entries,
    missevan_has_unknown_main_cv,
    manbo_has_unknown_main_cv,
    manbo_main_cv_entries,
    normalize,
    normalize_match,
    normalize_text_for_match,
    pick_first_episode_month,
    preferred_sound_id,
    request_manbo_json,
    remove_missevan_node as remove_missevan_store_node,
    safe_int,
    save_cache,
    save_json,
    save_missevan_store,
    select_main_cv_entries,
    split_csv,
    utc_now,
    MissevanRequester,
    preview_sound_ids,
)
from refresh_watch_counts import run_archive_retry_queue


MISSEVAN_BLOCKLIST = {"47639", "25812"}
MISSEVAN_INTRO_CV_SECTION_PATTERN = re.compile(
    r"^(?:[^A-Za-z0-9\u4e00-\u9fff]{0,20})?(?:配音组|配音|演员组|演员|CAST|CV)(?:[^A-Za-z0-9\u4e00-\u9fff]{0,20})?$",
    re.I,
)
MISSEVAN_INTRO_SECTION_PATTERN = re.compile(
    r"^(?:[^A-Za-z0-9\u4e00-\u9fff：:]{0,20})?"
    r"(?:[^：:]{1,20}(?:组|制作|字幕|参与配音)|(?:[^：:]{0,20})staff)"
    r"(?:[^A-Za-z0-9\u4e00-\u9fff：:]{0,20})?(?:[：:]\s*)?$",
    re.I,
)
# Double-dash credits may put the CV first; only add the single-dash format.
MISSEVAN_INTRO_ROLE_CV_PATTERN = re.compile(r"^(?P<role>[^：:—\n]{1,40})(?:[：:]|—(?!—))(?P<cv>.+)$")
MANBO_INTRO_CREDIT_LABEL_PATTERN = re.compile(
    r"^(?:主役(?:\s*CV)?|主要(?:配音|演员)|配音(?:演员|阵容|组)?|演员(?:阵容|组)?|"
    r"领衔(?:主演|配音)?|主演|CV|CAST)\s*[：:]\s*", re.I,
)
MISSEVAN_CV_SUFFIX_PATTERN = re.compile(r"\s*(?:@|＠|【|\[|（|\(|<|《).*$")
MISSEVAN_CV_ACCOUNT_END_PATTERN = re.compile(r"[\s、，,；;【\[（\(<《]")
MISSEVAN_INTRO_STAFF_ROLE_NAMES = {
    "声明",
    "配音团队",
    "配音导演",
    "声音导演",
    "导演",
    "录音棚",
    "录音",
    "录音师",
    "录制",
    "后期",
    "后期制作",
    "对轨",
    "画本",
    "编剧",
    "剧本",
    "剧本改编",
    "策划",
    "企划",
    "统筹",
    "监制",
    "制作人",
    "美工",
    "海报设计",
    "视觉设计",
    "题字",
    "商务",
    "商务宣传",
    "字幕",
    "宣传",
    "宣发",
    "出品",
    "发行",
    "配乐",
    "原创配乐",
    "作词",
    "作曲",
    "演唱",
    "编曲",
    "和声",
    "混音",
    "母带",
    "rap",
}
MANBO_MAINCV_OVERRIDES = {
    "1875551878436094023": {  # 重生之记忆裂痕 第一季：用户确认主役，接口前两位为配角。
        "ids": [1825104379909, 1867638054916],
        "extras": {
            1825104379909: {"display_name": "景向谁依", "role_name": "封亦"},
            1867638054916: {"display_name": "顾辰", "role_name": "席恙"},
        },
    },
    "2098564984379277328": {  # 重生之记忆裂痕 · 第二季：与第一季相同主役，保持归档。
        "ids": [1825104379909, 1867638054916],
        "extras": {
            1825104379909: {"display_name": "景向谁依", "role_name": "封亦"},
            1867638054916: {"display_name": "顾辰", "role_name": "席恙"},
        },
    },
    "1653464054477357115": {
        "ids": [1793456226309, 1942055112768, 2664739041286],  # 宫墙柳 + 魏超
        "extras": {
            2664739041286: {"display_name": "魏超", "role_name": ""},
        },
    },
    "2069403049792634966": {
        "ids": [1842233442307, 3053261148187],  # 木偶综合征
    },
}
MISSEVAN_MAINCV_OVERRIDES = {
    "97416": {  # 七秒记忆：用户确认主役，使用内部生成 CVID。
        "ids": [339335, 330255],
        "extras": {
            339335: {"display_name": "没想好.", "role_name": "陆沉舟"},
            330255: {"display_name": "岚夜", "role_name": "沈微雨"},
        },
    },
    "72383": {  # 捡到男鬼后脱单了 第二季：沿用第一、三季主役
        "ids": [1040, 1312],
        "extras": {
            1040: {"display_name": "赵毅", "role_name": "皮修"},
            1312: {"display_name": "林予曦", "role_name": "文熙"},
        },
    },
    "71321": [1759, 2048, 3177, 6957, 3349, 3427, 4940],  # 再世权臣 第一季
    "79826": [1759, 3349, 4940, 6957, 2048, 3427, 3177],  # 再世权臣 第二季
    "86827": [1759, 3427, 3349, 4940, 2048, 3177, 6957],  # 再世权臣 第三季（上）
    "90066": {
        "ids": [755, 3361, 3093, 3353, 3356, 1122],
        "extras": {
            755: {"display_name": "姜广涛", "role_name": "老板"},
            3361: {"display_name": "袁铭喆", "role_name": "医生"},
            3093: {"display_name": "郑希", "role_name": "扶苏"},
            3353: {"display_name": "文森", "role_name": "陆子冈"},
            3356: {"display_name": "胡良伟", "role_name": "胡亥"},
            1122: {"display_name": "倔强的小红", "role_name": "赵高"},
        },
    },  # 哑舍 第三册
    "91220": {
        "ids": [755, 3361, 3093, 3353, 3356, 1122],
        "extras": {
            755: {"display_name": "姜广涛", "role_name": "老板"},
            3361: {"display_name": "袁铭喆", "role_name": "医生"},
            3093: {"display_name": "郑希", "role_name": "扶苏"},
            3353: {"display_name": "文森", "role_name": "陆子冈"},
            3356: {"display_name": "胡良伟", "role_name": "胡亥"},
            1122: {"display_name": "倔强的小红", "role_name": "赵高"},
        },
    },  # 哑舍 第四册
    "92479": {
        "ids": [755, 3361, 3093, 3353, 3356, 1122],
        "extras": {
            755: {"display_name": "姜广涛", "role_name": "老板"},
            3361: {"display_name": "袁铭喆", "role_name": "医生"},
            3093: {"display_name": "郑希", "role_name": "扶苏"},
            3353: {"display_name": "文森", "role_name": "陆子冈"},
            3356: {"display_name": "胡良伟", "role_name": "胡亥"},
            1122: {"display_name": "倔强的小红", "role_name": "赵高"},
        },
    },  # 哑舍 第五册
    "95220": {
        "ids": [1159, 1070],  # 穿到包养文里搞事业：X杰 / 八千里路
        "extras": {
            1159: {"display_name": "X杰", "role_name": "岑越"},
            1070: {"display_name": "八千里路", "role_name": "时鄞"},
        },
    },
}
MISSEVAN_RECORD_FIELD_OVERRIDES = {
    "95512": {  # 守望青绿：平台没有主役信息
        "author": "中共重庆市委宣传部",
        "maincvs": [],
        "cvroles": {},
        "cvnames": {},
        "fallbackCvNames": [UNKNOWN_MAIN_CV_MARKER],
        "fallbackCvRoles": {},
    },
}


def build_manbo_cv_name_map() -> dict[int, str]:
    mapped: dict[int, str] = {}
    for payload in load_combined_map().values():
        manbo_id = payload.get("manboCvId")
        display_name = normalize(payload.get("displayName"))
        if manbo_id in (None, ""):
            continue
        if not display_name:
            continue
        mapped.setdefault(legacy_id(manbo_id), display_name)
    return mapped


def build_missevan_cv_name_map() -> dict[int, str]:
    mapped: dict[int, str] = {}
    for payload in load_combined_map().values():
        msv_id = payload.get("missevanCvId") or payload.get("cvId")
        display_name = normalize(payload.get("displayName"))
        if msv_id in (None, ""):
            continue
        if not display_name:
            continue
        mapped.setdefault(legacy_id(msv_id), display_name)
    return mapped


_missevan_cv_name_map_cache: dict[int, str] | None = None


def _get_missevan_cv_name_map() -> dict[int, str]:
    global _missevan_cv_name_map_cache
    if _missevan_cv_name_map_cache is None:
        _missevan_cv_name_map_cache = build_missevan_cv_name_map()
    return _missevan_cv_name_map_cache


MANBO_AUTHOR_PATTERNS = [
    re.compile(r"(?:晋江文学城|长佩文学)\s*(?P<author>[^，。；：:、,.!?！？\r\n]{1,40}?)\s*原(?:著|作)"),
    re.compile(r"(?P<author>[^，。；：:、,.!?！？\r\n]{1,40}?)\s*原(?:著|作)"),
]
MANBO_AUTHOR_NOISE_TOKENS = (
    "漫播",
    "APP",
    "app",
    "联合出品",
    "携手",
    "出品",
    "广播剧",
    "有声剧",
    "有声书",
    "有声漫",
)
MANBO_AUTHOR_SPLIT_PATTERN = re.compile(r"[\r\n|｜]+|[。！？!?]+")
MANBO_AUTHOR_STRIP_CHARS = "《》“”\"'‘’「」『』【】[]（）()<>〈〉·•-—:：;；,，。！？!?"
MANBO_AUTHOR_SOURCE_PREFIXES = (
    "晋江文学城",
    "晋江文学",
    "长佩文学",
    "长佩阅读",
    "克拉有读",
    "椿和文化",
    "豆瓣阅读",
    "豆腐阅读",
    "布咕阅读",
    "燎原阅读",
    "星悦文化",
    "酷威文化",
    "快看",
)


def normalize_manbo_catalog_name(value: object) -> str:
    name = normalize(value)
    return MANBO_CATALOG_NAME_ALIASES.get(name, name)


def clean_manbo_author_candidate(value: object) -> str:
    candidate = normalize(value)
    if not candidate:
        return ""
    candidate = re.sub(r"^(?:改编自|原名|小说|作品)\s*", "", candidate)
    prefix_pattern = "|".join(re.escape(item) for item in MANBO_AUTHOR_SOURCE_PREFIXES)
    candidate = re.sub(rf"^(?:{prefix_pattern})\s*", "", candidate)
    candidate = candidate.strip(MANBO_AUTHOR_STRIP_CHARS)
    candidate = normalize(candidate)
    candidate = re.sub(r"\s*(?:系列|作品|出品|制作|独家播出|独播).*$", "", candidate)
    candidate = re.sub(r"^[^A-Za-z0-9\u4e00-\u9fff]+", "", candidate)
    candidate = candidate.strip(MANBO_AUTHOR_STRIP_CHARS)
    candidate = normalize(candidate)
    if not candidate:
        return ""
    if len(candidate) > 20:
        return ""
    if any(token in candidate for token in MANBO_AUTHOR_NOISE_TOKENS):
        return ""
    if any(ch in candidate for ch in ("\n", "\r", "|", "｜")):
        return ""
    return candidate


def extract_manbo_author(desc: object) -> str:
    text = normalize(desc)
    if not text:
        return ""

    segments = [normalize(part) for part in MANBO_AUTHOR_SPLIT_PATTERN.split(str(desc or ""))]
    segments = [part for part in segments if part]
    for segment in segments or [text]:
        for pattern in MANBO_AUTHOR_PATTERNS:
            for match in pattern.finditer(segment):
                # "原著中" describes the source story and is not an author credit.
                # Without this guard, prose such as "这个人正是原著中的反派"
                # is incorrectly parsed as author="这个人正是".
                if segment[match.end() :].startswith("中"):
                    continue
                candidate = clean_manbo_author_candidate(match.group("author"))
                if candidate:
                    return candidate
    return ""


def _apply_missevan_maincv_override(drama_id: str, entries: list[dict], main_entries: list[dict]) -> list[dict]:
    override = MISSEVAN_MAINCV_OVERRIDES.get(drama_id)
    if not override:
        return main_entries
    if isinstance(override, list):
        override_ids = override
        extras = {}
    else:
        override_ids = override.get("ids") or []
        extras = override.get("extras") or {}
    indexed = {legacy_id(entry["cv_id"]): entry for entry in entries}
    overridden: list[dict] = []
    for cv_id in override_ids:
        if cv_id in indexed:
            overridden.append(indexed[cv_id])
            continue
        extra = extras.get(legacy_id(cv_id))
        if extra:
            overridden.append(
                {
                    "index": len(overridden),
                    "cv_id": legacy_id(cv_id),
                    "display_name": normalize(extra.get("display_name")),
                    "role_name": normalize(extra.get("role_name")),
                    "raw_role_name": normalize(extra.get("role_name")),
                }
            )
    return overridden or main_entries


def _missevan_cv_maps(main_entries: list[dict], missevan_cv_name_map: dict[int, str] | None = None) -> tuple[dict[str, str], dict[str, str]]:
    cvroles: dict[str, str] = {}
    cvnames: dict[str, str] = {}
    for entry in main_entries:
        cv_id = str(entry["cv_id"])
        cvnames[cv_id] = (missevan_cv_name_map or {}).get(legacy_id(entry["cv_id"]), entry["display_name"])
        if entry["role_name"]:
            cvroles[cv_id] = entry["role_name"]
    return cvroles, cvnames


def apply_missevan_record_field_overrides(node: dict, drama_id: str) -> dict:
    override = MISSEVAN_RECORD_FIELD_OVERRIDES.get(str(drama_id))
    if not override:
        return node
    updated = dict(node)
    for field, value in override.items():
        updated[field] = deepcopy(value)
    return updated


def missevan_intro_text_lines(intro: object) -> list[str]:
    text = str(intro or "")
    if not text:
        return []
    text = re.sub(r"(?i)<\s*br\s*/?\s*>", "\n", text)
    text = re.sub(r"(?i)</\s*p\s*>", "\n", text)
    text = re.sub(r"(?i)<\s*p(?:\s+[^>]*)?>", "\n", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    return [normalize(line) for line in re.split(r"[\r\n]+", text) if normalize(line)]


def extract_missevan_author(abstract: object) -> str:
    """Reuse credit extraction after converting the drama's HTML abstract to text."""
    return extract_manbo_author("\n".join(missevan_intro_text_lines(abstract)))


def clean_missevan_intro_cv_name(value: object) -> str:
    name = normalize(value)
    if not name:
        return ""
    name = MISSEVAN_CV_SUFFIX_PATTERN.sub("", name)
    name = re.split(r"[、，,；;]\s*", name, maxsplit=1)[0]
    return normalize(name)


def extract_missevan_intro_cv_identity(value: object) -> tuple[str, str]:
    raw = normalize(value)
    if not raw:
        return "", ""
    display_name = clean_missevan_intro_cv_name(raw)
    account_name = ""
    separator = re.search(r"[@＠]", raw)
    if separator:
        suffix = normalize(raw[separator.end() :])
        account_name = normalize(MISSEVAN_CV_ACCOUNT_END_PATTERN.split(suffix, maxsplit=1)[0])
        if normalize_match(account_name) == normalize_match(display_name):
            account_name = ""
    return display_name, account_name


def is_missevan_intro_narrator_role(role_name: object, *, voiceover_is_narration: bool = False) -> bool:
    role = re.sub(r"^(?:饰|cv)[:：]\s*", "", normalize_text_for_match(role_name), flags=re.I)
    narrator_roles = NARRATOR_ROLES | {"画外音"} if voiceover_is_narration else NARRATOR_ROLES
    if clean_role_name(role) in narrator_roles:
        return True
    parts = [normalize(part) for part in re.split(r"[/／|｜、，,\s]+", role) if normalize(part)]
    return bool(parts) and all(clean_role_name(part) in narrator_roles for part in parts)


def is_missevan_intro_staff_role(role_name: object) -> bool:
    role = normalize_match(role_name)
    if not role:
        return False
    return any(normalize_match(keyword) in role for keyword in MISSEVAN_INTRO_STAFF_ROLE_NAMES)


def has_missevan_intro_credit_text(value: str) -> bool:
    """Require Unicode letters or numbers; decorative separators are not credits."""
    return any(char.isalnum() for char in value)


def extract_missevan_intro_cv_candidates(
    intro: object, *, limit: int = 2, voiceover_is_narration: bool = False,
) -> list[dict]:
    lines = missevan_intro_text_lines(intro)
    candidates: list[dict] = []
    in_cv_section = False
    for line in lines:
        # Normalize only heading comparisons; keep role and CV spellings intact.
        section_line = unicodedata.normalize("NFKC", line)
        is_cv_heading = bool(MISSEVAN_INTRO_CV_SECTION_PATTERN.match(section_line))
        if is_cv_heading:
            in_cv_section = True
            continue
        if not in_cv_section:
            continue
        if line.startswith("参与配音") or (
            MISSEVAN_INTRO_SECTION_PATTERN.match(section_line) and not is_cv_heading
        ):
            break
        match = MISSEVAN_INTRO_ROLE_CV_PATTERN.match(line)
        if not match:
            continue
        role_name = normalize(match.group("role"))
        if not has_missevan_intro_credit_text(role_name):
            continue
        if (
            is_missevan_intro_narrator_role(role_name, voiceover_is_narration=voiceover_is_narration)
            or is_missevan_intro_staff_role(role_name)
        ):
            continue
        display_name, account_name = extract_missevan_intro_cv_identity(match.group("cv"))
        if not has_missevan_intro_credit_text(display_name):
            continue
        if any(item["display_name"] == display_name for item in candidates):
            continue
        candidate = {"role_name": role_name, "display_name": display_name}
        if account_name:
            candidate["account_name"] = account_name
        candidates.append(candidate)
        if len(candidates) >= limit:
            break
    return candidates


def missevan_cv_entry_from_combined_map(display_name: str, combined_map: dict) -> tuple[str | None, int | None, str]:
    matches = _missevan_cv_entries_from_combined_map(display_name, combined_map)
    if len(matches) == 1:
        return matches[0]
    return None, None, ""


def _missevan_cv_entries_from_combined_map(
    display_name: str,
    combined_map: dict,
) -> list[tuple[str, int, str]]:
    norm = normalize_match(display_name)
    matches: list[tuple[str, int, str]] = []
    for key, payload in (combined_map or {}).items():
        candidates = [key, payload.get("displayName"), *(payload.get("aliases") or [])]
        if norm not in {normalize_match(candidate) for candidate in candidates if normalize_match(candidate)}:
            continue
        cv_id = payload.get("missevanCvId") or payload.get("cvId")
        if cv_id in (None, ""):
            continue
        mapped_name = normalize(payload.get("displayName") or key or display_name)
        matches.append((str(key), legacy_id(cv_id), mapped_name))
    return sorted({(key, cv_id, name) for key, cv_id, name in matches})


def _missevan_cv_name_only_keys_from_combined_map(display_name: str, combined_map: dict) -> list[str]:
    norm = normalize_match(display_name)
    matches: set[str] = set()
    for key, payload in (combined_map or {}).items():
        candidates = [key, payload.get("displayName"), *(payload.get("aliases") or [])]
        if norm not in {normalize_match(candidate) for candidate in candidates if normalize_match(candidate)}:
            continue
        cv_id = payload.get("missevanCvId") or payload.get("cvId")
        if cv_id in (None, ""):
            matches.add(str(key))
    return sorted(matches)


def search_missevan_cv(name: str, requester: MissevanRequester) -> dict | None:
    query = quote(normalize(name))
    if not query:
        return None
    payload = requester.request_json(f"https://www.missevan.com/sound/getsearch?s={query}&type=4&p=1&page_size=20")
    rows = ((payload or {}).get("info") or {}).get("Datas") or []
    exact_rows = [row for row in rows if normalize_match(row.get("name")) == normalize_match(name)]
    if len(exact_rows) != 1:
        return None
    candidate = exact_rows[0] or {}
    cv_id = candidate.get("id")
    display_name = normalize(candidate.get("name"))
    if cv_id in (None, "") or not display_name:
        return None
    return {"cv_id": legacy_id(cv_id), "display_name": display_name}


@dataclass(frozen=True)
class MissevanCvMapUpsertResult:
    status: str
    replaced_generated_id: int | None = None
    conflicting_keys: tuple[str, ...] = ()


def upsert_missevan_cv_map_entry(
    combined_map: dict,
    display_name: str,
    cv_id: int,
    *,
    existing_key: str | None = None,
) -> MissevanCvMapUpsertResult:
    key = normalize(existing_key or display_name)
    if not key:
        return MissevanCvMapUpsertResult("unchanged")
    payload = dict(combined_map.get(key) or {})
    existing = payload.get("missevanCvId") or payload.get("cvId")
    replaced_generated_id: int | None = None
    if existing not in (None, "") and legacy_id(existing) != legacy_id(cv_id):
        if not is_generated_missevan_cvid(existing) or is_generated_missevan_cvid(cv_id):
            return MissevanCvMapUpsertResult("ambiguous", conflicting_keys=(key,))
        replaced_generated_id = legacy_id(existing)
    real_id_keys = [
        str(candidate_key)
        for candidate_key, candidate_payload in combined_map.items()
        if str(candidate_key) != key
        and (candidate_payload.get("missevanCvId") or candidate_payload.get("cvId")) not in (None, "")
        and legacy_id(candidate_payload.get("missevanCvId") or candidate_payload.get("cvId")) == legacy_id(cv_id)
    ]
    if len(real_id_keys) > 1:
        return MissevanCvMapUpsertResult("ambiguous", conflicting_keys=tuple(sorted(real_id_keys)))
    if len(real_id_keys) == 1 and (replaced_generated_id is not None or existing in (None, "")):
        target_key = real_id_keys[0]
        target = dict(combined_map[target_key])
        if has_conflicting_manbo_cvid(
            target.get("manboCvId"),
            payload.get("manboCvId"),
        ):
            return MissevanCvMapUpsertResult(
                "ambiguous",
                conflicting_keys=tuple(sorted((key, target_key))),
            )
        target_name = normalize(target.get("displayName") or target_key)
        aliases = [
            *(target.get("aliases") or []),
            *(payload.get("aliases") or []),
            normalize(payload.get("displayName")),
            key,
        ]
        target["aliases"] = list(
            dict.fromkeys(
                normalize(alias)
                for alias in aliases
                if normalize(alias) and normalize_match(alias) != normalize_match(target_name)
            )
        )
        if not target.get("cvKey") and payload.get("cvKey"):
            target["cvKey"] = payload["cvKey"]
        if not target.get("avatar") and payload.get("avatar"):
            target["avatar"] = payload.get("avatar")
        if target.get("manboCvId") in (None, "") and payload.get("manboCvId") not in (None, ""):
            target["manboCvId"] = payload.get("manboCvId")
        target["updatedAt"] = utc_now()
        if replaced_generated_id is not None:
            upgrade_note = f"自动生成 CVID {replaced_generated_id} 已合并到真实猫耳 CVID {legacy_id(cv_id)}"
            current_notes = normalize(target.get("notes"))
            if upgrade_note not in current_notes:
                target["notes"] = f"{current_notes}；{upgrade_note}" if current_notes else upgrade_note
        combined_map[target_key] = target
        del combined_map[key]
        return MissevanCvMapUpsertResult("updated", replaced_generated_id)
    payload["cvId"] = legacy_id(cv_id)
    payload["missevanCvId"] = legacy_id(cv_id)
    payload.setdefault("manboCvId", None)
    previous_name = normalize(payload.get("displayName") or key)
    next_name = normalize(display_name) or previous_name
    payload["displayName"] = next_name
    aliases = [*(payload.get("aliases") or []), previous_name]
    payload["aliases"] = list(
        dict.fromkeys(
            normalize(alias)
            for alias in aliases
            if normalize(alias) and normalize_match(alias) != normalize_match(next_name)
        )
    )
    payload.setdefault("avatar", "")
    payload["source"] = "missevan_intro_search"
    payload["updatedAt"] = utc_now()
    if replaced_generated_id is not None:
        payload["notes"] = f"自动生成 CVID {replaced_generated_id} 已升级为真实猫耳 CVID {legacy_id(cv_id)}"
    else:
        payload.setdefault("notes", "")
    combined_map[key] = payload
    return MissevanCvMapUpsertResult("updated", replaced_generated_id)


def apply_missevan_intro_cv_fallback(
    node: dict,
    drama_id: str,
    candidates: list[dict],
    *,
    combined_map: dict | None = None,
    search_cv=None,
    update_combined_map: bool = True,
    generated_cv_id_allocator=None,
    generated_id_replacements: dict[int, int] | None = None,
    cv_upgrade_ambiguities: list[str] | None = None,
    existing_entries_first: bool = False,
) -> dict:
    if not candidates:
        return node
    active_map = load_combined_map() if combined_map is None else combined_map
    search_func = search_cv
    updated_node = dict(node)
    resolved_entries: list[dict] = []
    unresolved_names: list[str] = []
    unresolved_roles: dict[str, str] = {}
    resolved_source_name_keys: set[str] = set()
    changed_map = False
    replaced_generated_ids: set[int] = set()
    existing_main_entries = missevan_main_cv_entries(node)
    existing_by_name: dict[str, list[dict]] = {}
    for entry in existing_main_entries:
        if entry["cv_id"] is None:
            continue
        name_key = normalize_match(entry["display_name"])
        if name_key:
            existing_by_name.setdefault(name_key, []).append(entry)

    for idx, candidate in enumerate(candidates):
        display_name = normalize(candidate.get("display_name"))
        account_name = normalize(candidate.get("account_name"))
        role_name = normalize(candidate.get("role_name"))
        if not has_missevan_intro_credit_text(display_name):
            continue
        if role_name and not has_missevan_intro_credit_text(role_name):
            continue
        existing_matches = existing_by_name.get(normalize_match(display_name), [])
        display_map_matches = _missevan_cv_entries_from_combined_map(display_name, active_map)
        display_name_only_keys = _missevan_cv_name_only_keys_from_combined_map(display_name, active_map)
        matched_map_key: str | None = None
        if len(existing_matches) == 1:
            cv_id = legacy_id(existing_matches[0]["cv_id"])
            mapped_name = normalize(existing_matches[0]["display_name"])
            if len(display_map_matches) == 1:
                matched_map_key = display_map_matches[0][0]
        else:
            if len(display_map_matches) == 1:
                matched_map_key, cv_id, mapped_name = display_map_matches[0]
            elif not display_map_matches and len(display_name_only_keys) == 1:
                matched_map_key = display_name_only_keys[0]
                cv_id = None
                mapped_name = normalize(
                    (active_map.get(matched_map_key) or {}).get("displayName") or matched_map_key
                )
            else:
                cv_id, mapped_name = None, ""
        final_name = mapped_name or display_name
        display_map_ambiguous = (
            len(display_map_matches) > 1 or len(display_name_only_keys) > 1
        ) and not (
            len(existing_matches) == 1
            and not is_generated_missevan_cvid(existing_matches[0]["cv_id"])
        )
        resolution_ambiguous = False

        def report_ambiguity(detail: str) -> None:
            nonlocal resolution_ambiguous
            resolution_ambiguous = True
            conflict = f"missevan:{display_name} account={account_name or '-'} {detail}"
            if cv_upgrade_ambiguities is not None and conflict not in cv_upgrade_ambiguities:
                cv_upgrade_ambiguities.append(conflict)

        def accept_real_match(found_cv_id: int, found_name: str) -> None:
            nonlocal cv_id, final_name, changed_map, resolution_ambiguous
            previous_generated_id = legacy_id(cv_id) if is_generated_missevan_cvid(cv_id) else None
            upsert_map = active_map if update_combined_map else dict(active_map)
            upsert_result = upsert_missevan_cv_map_entry(
                upsert_map,
                found_name,
                found_cv_id,
                existing_key=matched_map_key,
            )
            if upsert_result.status == "ambiguous":
                report_ambiguity(
                    f"generated={cv_id} real={found_cv_id} "
                    f"targets={','.join(upsert_result.conflicting_keys)}"
                )
                return
            if update_combined_map:
                replaced_id = upsert_result.replaced_generated_id or previous_generated_id
                if replaced_id is not None:
                    replaced_generated_ids.add(replaced_id)
                    if generated_id_replacements is not None:
                        generated_id_replacements[replaced_id] = found_cv_id
                    for existing_entry in existing_main_entries:
                        if existing_entry["cv_id"] == replaced_id:
                            existing_entry["cv_id"] = found_cv_id
                            existing_entry["display_name"] = found_name
                changed_map = upsert_result.status == "updated" or changed_map
            elif previous_generated_id is not None and previous_generated_id != found_cv_id:
                replaced_generated_ids.add(previous_generated_id)
                for existing_entry in existing_main_entries:
                    if existing_entry["cv_id"] == previous_generated_id:
                        existing_entry["cv_id"] = found_cv_id
                        existing_entry["display_name"] = found_name
            cv_id = found_cv_id
            final_name = found_name
            resolution_ambiguous = False

        if display_map_ambiguous:
            report_ambiguity("display name map has multiple targets")

        if (
            (cv_id is None or is_generated_missevan_cvid(cv_id))
            and account_name
            and not resolution_ambiguous
        ):
            account_matches = _missevan_cv_entries_from_combined_map(account_name, active_map)
            if len(account_matches) > 1:
                report_ambiguity("account map has multiple targets")
            elif len(account_matches) == 1:
                account_key, account_cv_id, account_display_name = account_matches[0]
                if not is_generated_missevan_cvid(account_cv_id):
                    accept_real_match(account_cv_id, account_display_name)
                    if (
                        not resolution_ambiguous
                        and update_combined_map
                        and matched_map_key is None
                        and account_key in active_map
                    ):
                        target = dict(active_map[account_key])
                        target_name = normalize(target.get("displayName") or account_key)
                        aliases = [normalize(alias) for alias in (target.get("aliases") or []) if normalize(alias)]
                        if (
                            normalize_match(display_name) != normalize_match(target_name)
                            and all(normalize_match(alias) != normalize_match(display_name) for alias in aliases)
                        ):
                            target["aliases"] = [*aliases, display_name]
                            target["updatedAt"] = utc_now()
                            active_map[account_key] = target
                            changed_map = True

        if (
            (cv_id is None or is_generated_missevan_cvid(cv_id))
            and not resolution_ambiguous
            and search_func is not None
        ):
            found_by_id: dict[int, dict] = {}
            search_names = list(
                dict.fromkeys(
                    name
                    for name in (display_name, account_name)
                    if name and normalize_match(name)
                )
            )
            for search_name in search_names:
                found = search_func(search_name)
                if not found:
                    continue
                found_cv_id = legacy_id(found["cv_id"])
                found_name = normalize(found.get("display_name") or search_name)
                if normalize_match(found_name) != normalize_match(search_name):
                    continue
                existing_found = found_by_id.get(found_cv_id)
                if existing_found is None:
                    found_by_id[found_cv_id] = {"cv_id": found_cv_id, "display_name": found_name}
            if len(found_by_id) > 1:
                report_ambiguity(f"search returned conflicting ids={','.join(map(str, sorted(found_by_id)))}")
            elif len(found_by_id) == 1:
                found = next(iter(found_by_id.values()))
                accept_real_match(legacy_id(found["cv_id"]), normalize(found["display_name"]))

        if cv_id is None and not resolution_ambiguous:
            if update_combined_map and generated_cv_id_allocator is not None:
                cv_id, created = ensure_generated_missevan_cv_entry(
                    active_map,
                    display_name,
                    allocator=generated_cv_id_allocator,
                )
                changed_map = changed_map or created
                final_name = display_name
            elif update_combined_map and ensure_name_only_cv_entry(active_map, display_name):
                changed_map = True
        if cv_id is None:
            if display_name not in unresolved_names:
                unresolved_names.append(display_name)
                if role_name:
                    unresolved_roles[display_name] = role_name
            continue
        resolved_entries.append(
            {
                "index": idx,
                "cv_id": legacy_id(cv_id),
                "display_name": final_name,
                "role_name": role_name,
                "raw_role_name": role_name,
            }
        )
        resolved_source_name_keys.update(
            name_key
            for name_key in (normalize_match(display_name), normalize_match(final_name))
            if name_key
        )

    limit = 4 if int(node.get("type") or 0) == 3 else 2
    final_resolved_entries: list[dict] = []
    seen_cv_ids: set[int] = set()
    entry_groups = (existing_main_entries, resolved_entries) if existing_entries_first else (resolved_entries, existing_main_entries)
    for group in entry_groups:
        for entry in group:
            cv_id = entry["cv_id"]
            if cv_id is None or cv_id in replaced_generated_ids or cv_id in seen_cv_ids or len(final_resolved_entries) >= limit:
                continue
            seen_cv_ids.add(cv_id)
            final_resolved_entries.append(
                {
                    "index": len(final_resolved_entries),
                    "cv_id": legacy_id(cv_id),
                    "display_name": entry["display_name"],
                    "role_name": entry["role_name"],
                    "raw_role_name": entry["role_name"],
                }
            )

    fallback_slots = max(limit - len(final_resolved_entries), 0)
    if existing_entries_first:
        resolved_name_keys = {
            normalize_match(entry["display_name"])
            for entry in final_resolved_entries
            if normalize_match(entry["display_name"])
        }
        resolved_name_keys.update(resolved_source_name_keys)
        merged_unresolved_names: list[str] = []
        merged_unresolved_roles: dict[str, str] = {}
        for entry in existing_main_entries:
            if entry["cv_id"] is not None:
                continue
            display_name = normalize(entry["display_name"])
            name_key = normalize_match(display_name)
            if not display_name or name_key in resolved_name_keys or display_name in merged_unresolved_names:
                continue
            merged_unresolved_names.append(display_name)
            if entry["role_name"]:
                merged_unresolved_roles[display_name] = entry["role_name"]
        for display_name in unresolved_names:
            name_key = normalize_match(display_name)
            if name_key in resolved_name_keys or display_name in merged_unresolved_names:
                continue
            merged_unresolved_names.append(display_name)
            if display_name in unresolved_roles:
                merged_unresolved_roles[display_name] = unresolved_roles[display_name]
        unresolved_names = merged_unresolved_names
        unresolved_roles = merged_unresolved_roles
    unresolved_names = unresolved_names[:fallback_slots]
    unresolved_roles = {name: unresolved_roles[name] for name in unresolved_names if name in unresolved_roles}

    if final_resolved_entries:
        updated_node["maincvs"] = [legacy_id(entry["cv_id"]) for entry in final_resolved_entries]
        cvroles, cvnames = _missevan_cv_maps(final_resolved_entries, _get_missevan_cv_name_map())
        updated_node["cvnames"] = cvnames
        updated_node["cvroles"] = cvroles
    if unresolved_names:
        updated_node["fallbackCvNames"] = unresolved_names
        updated_node["fallbackCvRoles"] = unresolved_roles
    else:
        updated_node.pop("fallbackCvNames", None)
        updated_node.pop("fallbackCvRoles", None)
    if changed_map and update_combined_map:
        save_combined_map(active_map)
    return updated_node


def missevan_target_main_cv_count(drama_type: int | None) -> int:
    return 4 if int(drama_type or 0) == 3 else 2


def fetch_missevan_episode_intro_rows(
    requester: MissevanRequester,
    drama_id: str,
) -> list[dict]:
    payload = requester.request_json(
        f"https://www.missevan.com/dramaapi/getdramaepisodedetails?drama_id={drama_id}&p=1&page_size=100"
    )
    rows_by_id: dict[int, dict] = {}
    for raw in (((payload or {}).get("info") or {}).get("Datas") or []):
        sound_id = raw.get("id")
        if not is_numeric_drama_id(sound_id):
            continue
        numeric_id = int(sound_id)
        rows_by_id.setdefault(
            numeric_id,
            {
                "sound_id": numeric_id,
                "title": normalize(raw.get("soundstr")),
                "intro": raw.get("intro") or "",
            },
        )
    return [rows_by_id[sound_id] for sound_id in sorted(rows_by_id)]


def is_missevan_preview_intro_title(title: object) -> bool:
    return is_missevan_preview_title(title)


def collect_missevan_episode_intro_candidates(
    rows: list[dict],
    *,
    method: str,
    drama_title: str = "",
    excluded_names: set[str] | None = None,
    candidate_limit: int = 2,
) -> list[dict]:
    if method == "showcase":
        selected = [row for row in rows if "声展" in normalize(row.get("title"))][:2]
    elif method == "preview":
        selected = [row for row in rows if is_missevan_preview_intro_title(row.get("title"))]
    elif method == "first_episode":
        title_key = normalize_match(drama_title)
        selected = [
            row for row in rows
            if match_first_episode(row.get("title"))
            or (title_key and title_key in normalize_match(row.get("title")))
        ][:1]
    else:
        raise ValueError(f"Unsupported Missevan intro method: {method}")

    seen_names = set(excluded_names or set())
    candidates: list[dict] = []
    for row in selected:
        for candidate in extract_missevan_intro_cv_candidates(row.get("intro"), limit=100):
            name_key = normalize_match(candidate.get("display_name"))
            if not name_key or name_key in seen_names:
                continue
            seen_names.add(name_key)
            candidates.append(candidate)
            if len(candidates) >= candidate_limit:
                return candidates
    return candidates


def build_missevan_base_node(
    info: dict, drama_type: int | None, *, existing_author: object = None,
) -> tuple[dict, list[dict]]:
    drama = info.get("drama") or {}
    drama_id = str(drama.get("id") or "").strip()
    entries = build_missevan_cv_entries(info)
    main_entries = select_main_cv_entries(entries, int(drama_type or 0))
    main_entries = _apply_missevan_maincv_override(drama_id, entries, main_entries)
    cvroles, cvnames = _missevan_cv_maps(main_entries, _get_missevan_cv_name_map())
    return {
        "title": normalize(drama.get("name")),
        "dramaId": int(drama["id"]),
        "soundIds": all_sound_ids(info),
        "maincvs": [legacy_id(entry["cv_id"]) for entry in main_entries],
        "type": None if drama_type is None else int(drama_type),
        "cvroles": cvroles,
        "cvnames": cvnames,
        "catalog": None if drama.get("catalog") in (None, "") else int(drama["catalog"]),
        "cover": normalize(drama.get("cover")),
        "createTime": "",
        "author": existing_author if normalize(existing_author) else (
            normalize(drama.get("author")) or extract_missevan_author(drama.get("abstract"))
        ),
        "needpay": safe_int(drama.get("pay_type")) != 0 and safe_int(drama.get("price")) > 0,
        "is_member": missevan_is_member_from_infos(info),
    }, entries


def missevan_is_member_from_infos(drama_info: dict, sound_info: dict | None = None) -> bool:
    drama = (drama_info or {}).get("drama") or {}
    if drama.get("vip") not in (None, ""):
        return safe_int(drama.get("vip")) == 1
    sound_drama = ((sound_info or {}).get("drama") or {})
    return safe_int(sound_drama.get("vip")) == 1


def apply_missevan_sound_maincvs(node: dict, drama_id: str, base_entries: list[dict], sound_info: dict) -> dict:
    preview_entries = build_missevan_main_cv_entries(sound_info)
    if not preview_entries:
        return node
    return apply_missevan_main_cv_entries(node, drama_id, base_entries, preview_entries)


def merge_missevan_main_cv_entries(sound_infos: list[dict]) -> list[dict]:
    merged: list[dict] = []
    seen_cv_ids: set[int] = set()
    for sound_info in sound_infos:
        for entry in build_missevan_main_cv_entries(sound_info):
            cv_id = legacy_id(entry["cv_id"])
            if cv_id in seen_cv_ids:
                continue
            seen_cv_ids.add(cv_id)
            merged.append(entry)
    return merged


def append_unique_missevan_main_cv_entries(target: list[dict], entries: list[dict], seen_cv_ids: set[int], stop_at: int | None = None) -> None:
    for entry in entries:
        if stop_at is not None and len(target) >= stop_at:
            return
        cv_id = legacy_id(entry["cv_id"])
        if cv_id in seen_cv_ids:
            continue
        seen_cv_ids.add(cv_id)
        target.append(entry)


def merge_missevan_min_two_main_cv_entries(
    preview_sound_infos: list[dict],
    first_episode_sound_info: dict,
    base_entries: list[dict],
    drama_type: int | None,
) -> list[dict]:
    merged: list[dict] = []
    seen_cv_ids: set[int] = set()
    append_unique_missevan_main_cv_entries(
        merged,
        merge_missevan_main_cv_entries(preview_sound_infos),
        seen_cv_ids,
    )
    append_unique_missevan_main_cv_entries(
        merged,
        build_missevan_main_cv_entries(first_episode_sound_info),
        seen_cv_ids,
    )
    if len(merged) >= 2:
        return merged

    append_unique_missevan_main_cv_entries(
        merged,
        select_main_cv_entries(base_entries, int(drama_type or 0)),
        seen_cv_ids,
        stop_at=2,
    )
    return merged


def apply_missevan_main_cv_entries(node: dict, drama_id: str, base_entries: list[dict], main_entries: list[dict]) -> dict:
    if not main_entries:
        return node
    final_entries = _apply_missevan_maincv_override(drama_id, base_entries, main_entries)
    cvroles, cvnames = _missevan_cv_maps(final_entries, _get_missevan_cv_name_map())
    updated_node = dict(node)
    updated_node["maincvs"] = [legacy_id(entry["cv_id"]) for entry in final_entries]
    updated_node["cvroles"] = cvroles
    updated_node["cvnames"] = cvnames
    return updated_node


def apply_missevan_merged_sound_maincvs(node: dict, drama_id: str, base_entries: list[dict], sound_infos: list[dict]) -> dict:
    preview_entries = merge_missevan_main_cv_entries(sound_infos)
    if not preview_entries:
        return node
    return apply_missevan_main_cv_entries(node, drama_id, base_entries, preview_entries)


def resolve_missevan_type(raw_type: object) -> int:
    if isinstance(raw_type, str):
        type_name = normalize(raw_type)
        if type_name == "全年龄":
            return 3
        if type_name == "纯爱":
            return 4
        if type_name == "言情":
            return 6
        try:
            return int(type_name)
        except ValueError:
            return 3
    try:
        return int(raw_type or 0)
    except (TypeError, ValueError):
        return 3


def remove_missevan_node(store: dict, series_title: str, season_key: str) -> None:
    remove_missevan_store_node(store, series_title, season_key)


def refresh_missevan(
    *,
    target_drama_ids: set[str] | None = None,
    force: bool = True,
    update_counts: bool = True,
    all_age_only: bool = False,
    generated_cv_id_allocator=None,
    generated_id_replacements: dict[int, int] | None = None,
    cv_upgrade_ambiguities: list[str] | None = None,
) -> dict:
    store = load_json(MISSEVAN_INFO_PATH, {})
    cache = load_cache(MISSEVAN_COUNTS_PATH) if update_counts else {"_meta": {"updated_at": None}, "counts": {}}
    requester = MissevanRequester()
    unknown_catalogs: set[int] = set()
    missing_catalog = 0
    processed = 0
    count_entries_updated = 0
    skipped = 0
    archived = 0
    failed = 0
    archive_candidates: dict[str, dict[str, str]] = {}
    rejected: list[dict[str, str]] = []

    pending_nodes = list(iter_missevan_nodes(store))
    request_nodes: list[tuple[int, str, str, dict, str, bool]] = []

    for idx, (series_title, season_key, node) in enumerate(pending_nodes, start=1):
        drama_id = str(node.get("dramaId") or "").strip()
        if not drama_id or drama_id in MISSEVAN_BLOCKLIST or is_excluded_drama("missevan", drama_id):
            continue
        if target_drama_ids is not None and drama_id not in target_drama_ids:
            continue
        if all_age_only and int(node.get("type") or 0) != 3:
            continue
        overridden_node = apply_missevan_record_field_overrides(node, drama_id)
        if overridden_node is not node:
            node.clear()
            node.update(overridden_node)
        manual_unknown_main_cv = missevan_has_unknown_main_cv(node)
        cached = (cache.get("counts") or {}).get(drama_id) or {}
        if (
            not force
            and "catalog" in node
            and "createTime" in node
            and node.get("maincvs") is not None
            and "author" in node
            and "needpay" in node
            and "is_member" in node
            and (not update_counts or cached.get("view_count") is not None)
        ):
            skipped += 1
            continue

        request_nodes.append((idx, series_title, season_key, node, drama_id, manual_unknown_main_cv))

    def request_one(context: tuple[int, str, str, dict, str, bool], request_number: int) -> dict:
        _idx, _series_title, _season_key, _node, drama_id, _manual_unknown_main_cv = context
        print(f"[猫耳] 正在刷新 ID={drama_id}，请求 {request_number}/4")
        payload = requester.request_json(f"https://www.missevan.com/dramaapi/getdrama?drama_id={drama_id}")
        checked_missevan_info(payload, drama_id)
        return payload

    def save_count(drama_id: str, count: int, name: str) -> None:
        nonlocal count_entries_updated
        cache["counts"][drama_id] = {"name": name, "view_count": count, "fetched_at": utc_now()}
        count_entries_updated += 1

    def recover_count(context: tuple[int, str, str, dict, str, bool], reason: str) -> bool:
        _idx, series_title, _season_key, node, drama_id, _manual_unknown_main_cv = context
        if not update_counts:
            print(f"[猫耳] 通过 dramaId 查询剧集失败 ID={drama_id} title={series_title} reason={reason}")
            return False
        count = fetch_missevan_fallback_view_count(requester, drama_id, node, reason=reason)
        if count is None:
            return False
        previous = cache["counts"].get(drama_id) or {}
        save_count(drama_id, count, normalize(previous.get("name") or node.get("title") or series_title))
        return True

    def on_request_error(context: tuple[int, str, str, dict, str, bool], exc: Exception) -> bool:
        nonlocal failed
        if "HTTP_418" in str(exc):
            return False
        if not recover_count(context, str(exc)):
            failed += 1
        return True

    def on_archive(context: tuple[int, str, str, dict, str, bool], reason: str) -> None:
        nonlocal archived, failed
        _idx, series_title, season_key, node, drama_id, _manual_unknown_main_cv = context
        if ARCHIVE_ENABLED["missevan"]:
            candidate = {"archivedAt": utc_now(), "archivedReason": reason}
            # Disabling count refresh must not discard the existing count
            # when the drama itself is moved into the archive.
            archive_cache = cache if update_counts else load_cache(MISSEVAN_COUNTS_PATH)
            apply_local_archive_candidates("missevan", store, archive_cache, {drama_id: candidate})
            save_cache(MISSEVAN_COUNTS_PATH, archive_cache)
            archive_candidates[drama_id] = candidate
            archived += 1
            message = "403归档"
        else:
            if not recover_count(context, f"连续4次 {reason}"):
                failed += 1
            return
        save_missevan_store(MISSEVAN_INFO_PATH, store)
        if update_counts:
            save_cache(MISSEVAN_COUNTS_PATH, cache)
        print(f"[猫耳] {message} ID={drama_id} {season_key} title={normalize(node.get('title') or series_title)}")

    def process_success(
        context: tuple[int, str, str, dict, str, bool],
        drama_payload: dict,
    ) -> None:
        nonlocal missing_catalog, processed, failed
        idx, series_title, season_key, node, drama_id, manual_unknown_main_cv = context

        info = checked_missevan_info(drama_payload, drama_id)
        drama = info.get("drama") or {}
        remote_title = normalize(drama.get("name"))
        remote_catalog = drama.get("catalog")
        if not remote_title or not is_target_catalog("missevan", remote_catalog):
            reason = "empty title" if not remote_title else f"non-target catalog={remote_catalog}"
            rejected.append({"dramaId": drama_id, "reason": reason})
            is_placeholder = not normalize(node.get("title")) or normalize(node.get("title")).startswith("__pending__")
            if is_placeholder:
                remove_missevan_node(store, series_title, season_key)
                cache.get("counts", {}).pop(drama_id, None)
                print(f"[猫耳] rejected ID={drama_id}: {reason}")
            else:
                print(f"[猫耳] WARN existing record rejected by current detail ID={drama_id}: {reason}")
            return
        sound_id, used_preview_sound = preferred_sound_id(info)
        preview_sound_id_list = preview_sound_ids(info)
        first_episode_sound_id = first_main_episode_sound_id(info)
        current_type = node.get("type")
        drama_type: int | None = None if current_type in (None, "") else int(current_type)
        create_month = normalize(node.get("createTime"))
        sound_info: dict = {}
        preview_sound_infos: list[dict] = []
        sound_infos_by_id: dict[str, dict] = {}

        def fetch_sound_info(fetch_sound_id: str) -> dict:
            if fetch_sound_id not in sound_infos_by_id:
                payload = requester.request_json(
                    f"https://www.missevan.com/dramaapi/getdramabysound?sound_id={fetch_sound_id}"
                )
                sound_infos_by_id[fetch_sound_id] = checked_missevan_info(
                    payload, drama_id, sound_id=fetch_sound_id,
                )
            return sound_infos_by_id[fetch_sound_id]

        should_fetch_sound = bool(sound_id) and (used_preview_sound or drama_type is None or not create_month)
        if should_fetch_sound and sound_id:
            target_sound_ids = preview_sound_id_list if used_preview_sound and preview_sound_id_list else [sound_id]
            for fetch_sound_id in target_sound_ids:
                fetched_sound_info = fetch_sound_info(fetch_sound_id)
                if not sound_info:
                    sound_info = fetched_sound_info
                preview_sound_infos.append(fetched_sound_info)
            sound_drama = sound_info.get("drama") or {}
            episodes = (sound_info.get("episodes") or {}).get("episode") or []
            if drama_type is None:
                drama_type = resolve_missevan_type(sound_drama.get("type"))
            if not create_month:
                create_month = pick_first_episode_month(episodes, title_key="name", time_key="create_time", milliseconds=False)
        updated_node, base_entries = build_missevan_base_node(info, drama_type, existing_author=node.get("author"))
        updated_node["is_member"] = missevan_is_member_from_infos(info, sound_info)
        maincv_preview_sound_infos = preview_sound_infos if used_preview_sound else []
        should_fill_two_maincvs = int(drama_type or 0) in (4, 6)
        episode_sound_info: dict = {}
        should_try_first_episode_maincvs = not manual_unknown_main_cv and bool(first_episode_sound_id)
        if should_try_first_episode_maincvs:
            episode_sound_info = fetch_sound_info(first_episode_sound_id)
        if manual_unknown_main_cv:
            updated_node["maincvs"] = []
            updated_node["cvroles"] = {}
            updated_node["cvnames"] = {}
            updated_node["fallbackCvNames"] = [UNKNOWN_MAIN_CV_MARKER]
            updated_node["fallbackCvRoles"] = {}
        elif should_fill_two_maincvs:
            merged_main_entries = merge_missevan_min_two_main_cv_entries(maincv_preview_sound_infos, episode_sound_info, base_entries, drama_type)
            updated_node = apply_missevan_main_cv_entries(updated_node, drama_id, base_entries, merged_main_entries)
        else:
            updated_node = apply_missevan_merged_sound_maincvs(
                updated_node, drama_id, base_entries,
                [*maincv_preview_sound_infos, episode_sound_info],
            )
        target_main_cv_count = missevan_target_main_cv_count(drama_type)
        if not manual_unknown_main_cv and len(missevan_main_cv_entries(updated_node)) < target_main_cv_count:
            try:
                intro_rows = fetch_missevan_episode_intro_rows(requester, drama_id)
                allowed_sound_ids = set(all_sound_ids(info))
                intro_rows = [row for row in intro_rows if str(row["sound_id"]) in allowed_sound_ids]
                existing_names = {
                    normalize_match(entry["display_name"])
                    for entry in missevan_main_cv_entries(updated_node)
                    if normalize_match(entry["display_name"])
                }
                showcase_candidates = collect_missevan_episode_intro_candidates(
                    intro_rows,
                    method="showcase",
                    excluded_names=existing_names,
                )
                updated_node = apply_missevan_intro_cv_fallback(
                    updated_node,
                    drama_id,
                    showcase_candidates,
                    search_cv=lambda cv_name: search_missevan_cv(cv_name, requester),
                    generated_cv_id_allocator=generated_cv_id_allocator,
                    generated_id_replacements=generated_id_replacements,
                    cv_upgrade_ambiguities=cv_upgrade_ambiguities,
                    existing_entries_first=True,
                )
                if len(missevan_main_cv_entries(updated_node)) < target_main_cv_count:
                    used_names = {
                        normalize_match(entry["display_name"])
                        for entry in missevan_main_cv_entries(updated_node)
                        if normalize_match(entry["display_name"])
                    }
                    preview_candidates = collect_missevan_episode_intro_candidates(
                        intro_rows,
                        method="preview",
                        excluded_names=used_names,
                    )
                    updated_node = apply_missevan_intro_cv_fallback(
                        updated_node,
                        drama_id,
                        preview_candidates,
                        search_cv=lambda cv_name: search_missevan_cv(cv_name, requester),
                        generated_cv_id_allocator=generated_cv_id_allocator,
                        generated_id_replacements=generated_id_replacements,
                        cv_upgrade_ambiguities=cv_upgrade_ambiguities,
                        existing_entries_first=True,
                    )
                if len(missevan_main_cv_entries(updated_node)) < target_main_cv_count:
                    used_names = {
                        normalize_match(entry["display_name"])
                        for entry in missevan_main_cv_entries(updated_node)
                        if normalize_match(entry["display_name"])
                    }
                    first_episode_candidates = collect_missevan_episode_intro_candidates(
                        intro_rows, method="first_episode", excluded_names=used_names,
                        drama_title=remote_title,
                        candidate_limit=target_main_cv_count - len(missevan_main_cv_entries(updated_node)),
                    )
                    updated_node = apply_missevan_intro_cv_fallback(
                        updated_node, drama_id, first_episode_candidates,
                        search_cv=lambda cv_name: search_missevan_cv(cv_name, requester),
                        generated_cv_id_allocator=generated_cv_id_allocator,
                        generated_id_replacements=generated_id_replacements,
                        cv_upgrade_ambiguities=cv_upgrade_ambiguities,
                        existing_entries_first=True,
                    )
            except Exception:
                save_missevan_store(MISSEVAN_INFO_PATH, store)
                if update_counts:
                    save_cache(MISSEVAN_COUNTS_PATH, cache)
                raise
        updated_node = apply_missevan_record_field_overrides(updated_node, drama_id)
        updated_node["createTime"] = create_month
        if "paidSoundIds" in node:
            updated_node["paidSoundIds"] = node["paidSoundIds"]

        catalog = updated_node.get("catalog")
        if catalog is None:
            missing_catalog += 1
        elif int(catalog) not in set(MISSEVAN_CATALOG_NAME_BY_ID):
            unknown_catalogs.add(int(catalog))

        if update_counts:
            count = missevan_view_count(drama)
            if count is not None:
                save_count(drama_id, count, normalize(drama.get("name") or updated_node.get("title") or series_title))
            elif not recover_count(context, "getdrama 未返回有效播放量"):
                failed += 1
        store[str(drama_id)] = updated_node
        processed += 1
        if processed % 10 == 0 or idx == len(pending_nodes):
            save_missevan_store(MISSEVAN_INFO_PATH, store)
            if update_counts:
                save_cache(MISSEVAN_COUNTS_PATH, cache)

    try:
        run_archive_retry_queue(
            "missevan",
            request_nodes,
            drama_id_of=lambda context: context[4],
            request_one=request_one,
            on_success=process_success,
            on_archive=on_archive,
            on_request_error=on_request_error,
            retry_delays=ARCHIVE_RETRY_DELAYS,
        )
    except Exception as exc:
        save_missevan_store(MISSEVAN_INFO_PATH, store)
        if update_counts:
            save_cache(MISSEVAN_COUNTS_PATH, cache)
        print(
            "Failed while refreshing 猫耳 metadata. Progress has been saved. "
            f"error={type(exc).__name__}: {exc}"
        )
        raise

    save_missevan_store(MISSEVAN_INFO_PATH, store)
    if update_counts:
        save_cache(MISSEVAN_COUNTS_PATH, cache)
    return {
        "processed": processed,
        "count_entries_updated": count_entries_updated,
        "skipped": skipped,
        "unknown_catalogs": sorted(unknown_catalogs),
        "missing_catalog": missing_catalog,
        "archived": archived,
        "archive_candidates": deepcopy(archive_candidates),
        "failed": failed,
        "last_backoff_seconds": requester.last_backoff_seconds,
        "request_count": requester.request_count,
        "rejected": rejected,
        "cv_upgrade_ambiguities": list(cv_upgrade_ambiguities or []),
    }


def upsert_missevan_drama_ids(
    drama_ids: list[str],
    *,
    force: bool = True,
    generated_cv_id_allocator=None,
    generated_id_replacements: dict[int, int] | None = None,
    cv_upgrade_ambiguities: list[str] | None = None,
) -> dict:
    excluded = [str(value) for value in drama_ids if is_excluded_drama("missevan", value)]
    if excluded:
        raise ValueError(f"Excluded 猫耳 dramaIds: {', '.join(excluded)}")
    store = load_json(MISSEVAN_INFO_PATH, {})
    existing_ids = {str(node.get("dramaId") or "").strip() for _series_title, _season_key, node in iter_missevan_nodes(store)}
    for drama_id in drama_ids:
        drama_id = str(drama_id).strip()
        if drama_id in existing_ids:
            continue
        title_key = f"__pending__{drama_id}"
        store[drama_id] = {"dramaId": int(drama_id), "title": title_key}
    save_missevan_store(MISSEVAN_INFO_PATH, store)
    return refresh_missevan(
        target_drama_ids={str(item) for item in drama_ids},
        force=force,
        generated_cv_id_allocator=generated_cv_id_allocator,
        generated_id_replacements=generated_id_replacements,
        cv_upgrade_ambiguities=cv_upgrade_ambiguities,
    )


def extract_manbo_intro_cv_candidates(desc: object, *, limit: int = 2) -> list[dict]:
    candidates = extract_missevan_intro_cv_candidates(desc, limit=limit, voiceover_is_narration=True)
    # Manbo also embeds credits inline: 梵叶（旁白）、一礼（楚淮予）等精彩演绎。
    for line in missevan_intro_text_lines(desc):
        if not re.search(r"演绎|配音|饰演|领衔|主演|(?:演员|主役|CV|CAST)\s*[：:]", line, re.I):
            continue
        for match in re.finditer(
            r"(?:^|[、，,；;])\s*(?P<cv>[^、，,；;()（）]{1,40})[（(](?P<role>[^()（）]{1,40})[）)]",
            line,
        ):
            role = normalize(match.group("role"))
            credit_name = MANBO_INTRO_CREDIT_LABEL_PATTERN.sub("", normalize(match.group("cv")))
            name = clean_missevan_intro_cv_name(credit_name)
            if (
                not name
                or is_missevan_intro_narrator_role(role, voiceover_is_narration=True)
                or is_missevan_intro_staff_role(role)
            ):
                continue
            if all(normalize_match(row["display_name"]) != normalize_match(name) for row in candidates):
                candidates.append({"display_name": name, "role_name": role})
    return candidates[:limit]


def search_manbo_cv(name: str) -> dict | None:
    payload = request_manbo_json(
        "https://api.kilamanbo.com/api/v530/search/page/content/new"
        f"?type=3&keyWord={quote(normalize(name))}&pageNo=1&pageSize=20"
    )
    header = payload.get("h") or {}
    if safe_int(header.get("code"), 200) != 200:
        raise RuntimeError(f"Manbo CV search failed: {header.get('msg')}")
    body = payload.get("b")
    if not isinstance(body, dict):
        raise RuntimeError("Manbo CV search response is missing its body")
    groups = body.get("searchStructureNewRespList", body.get("searchStructureRespList"))
    if not isinstance(groups, list):
        raise RuntimeError("Manbo CV search response is missing its result list")
    matches = {}
    for group in groups:
        for row in group.get("timelineItemResp") or []:
            user = row.get("userResp") or {}
            if normalize_match(user.get("nickname")) != normalize_match(name):
                continue
            cv_id = safe_int(user.get("id"))
            if cv_id > 0:
                matches[cv_id] = {"manboCvId": cv_id, "display_name": normalize(user.get("nickname"))}
    return next(iter(matches.values())) if len(matches) == 1 else None


def apply_manbo_intro_cv_fallback(
    record: dict, desc: object, *, combined_map: dict, search_cv=None, generated_cv_id_allocator=None,
) -> dict:
    drama_id = str(record.get("dramaId") or "")
    if manbo_has_unknown_main_cv(record) or drama_id in MANBO_MAINCV_OVERRIDES:
        return record
    original_entries = manbo_main_cv_entries(record)
    entries = [
        entry for entry in original_entries
        if not is_missevan_intro_narrator_role(entry["role_name"], voiceover_is_narration=True)
    ]
    limit = 4 if int(record.get("type") or 0) == 3 else 2
    if len(entries) >= limit:
        return record
    candidates = extract_manbo_intro_cv_candidates(desc, limit=limit + len(entries))
    for candidate in candidates:
        if len(entries) >= limit:
            break
        name = candidate["display_name"]
        if any(normalize_match(name) in {normalize_match(e["display_name"]), normalize_match(e["nickname"])} for e in entries):
            continue
        keys = [key for key, value in combined_map.items() if normalize_match(name) in {
            normalize_match(alias) for alias in [key, value.get("displayName"), *(value.get("aliases") or [])]
            if normalize(alias)
        }]
        if len(keys) > 1:
            print(f"[漫播] ambiguous intro CV skipped: {name}")
            continue
        mapped = combined_map[keys[0]] if keys else {}
        cv_id = legacy_id(mapped.get("manboCvId")) or None
        missevan_id = legacy_id(mapped.get("missevanCvId") or mapped.get("cvId")) or None
        canonical = normalize(mapped.get("displayName") or (keys[0] if keys else name))
        if (cv_id is None or is_generated_manbo_cvid(cv_id)) and search_cv is not None:
            found = search_cv(name) or {}
            cv_id = legacy_id(found.get("manboCvId")) or cv_id
            missevan_id = legacy_id(found.get("missevanCvId")) or missevan_id
        if cv_id is None and generated_cv_id_allocator is not None:
            cv_id, _created = ensure_generated_manbo_cv_entry(
                combined_map, canonical, allocator=generated_cv_id_allocator,
            )
        if any(normalize_match(e["display_name"]) == normalize_match(canonical)
               or (cv_id is not None and e["cv_id"] == cv_id) for e in entries):
            continue
        entries.append({"cv_id": cv_id, "missevan_cv_id": missevan_id,
                        "display_name": canonical, "nickname": name, "role_name": candidate["role_name"]})
    if not candidates or entries == original_entries:
        return record
    updated = dict(record)
    updated["mainCvIds"] = [entry["cv_id"] for entry in entries]
    updated["mainCvMissevanIds"] = [entry["missevan_cv_id"] for entry in entries]
    updated["mainCvNames"] = [entry["display_name"] for entry in entries]
    updated["mainCvNicknames"] = [entry["nickname"] for entry in entries]
    updated["mainCvRoleNames"] = [entry["role_name"] for entry in entries]
    return updated


def _select_manbo_cast(entries: list[dict], *, include_narrators: bool = False) -> list[dict]:
    by_cv_id: dict[int, dict] = {}
    for entry in entries:
        if not include_narrators and is_missevan_intro_narrator_role(
            entry["raw_role_name"], voiceover_is_narration=True,
        ):
            continue
        by_cv_id.setdefault(entry["cv_id"], entry)
    return list(by_cv_id.values())


def build_manbo_record(
    record: dict, payload: dict, manbo_cv_name_map: dict[int, str] | None = None,
    *, combined_map: dict | None = None, search_cv=None,
    generated_cv_id_allocator=None,
) -> dict:
    data = payload.get("data") or {}
    # ID-based manual rules must participate in the first refresh decision too.
    manual_unknown_main_cv = manbo_has_unknown_main_cv(apply_manbo_record_field_overrides(record))
    catalog = data.get("catelog")
    if catalog is None:
        catalog = data.get("category")
    category_resp = data.get("radioDramaCategoryResp") or {}
    labels = data.get("categoryLabels") or []
    drama_type = infer_type_from_labels(labels)
    entries = build_manbo_cv_entries(data)
    main_entries = []
    override_main = MANBO_MAINCV_OVERRIDES.get(str(record.get("dramaId") or ""))
    primary_entries = []
    primary_rows = data.get("cvPerformMainRespList")
    if isinstance(primary_rows, list):
        primary_entries = _select_manbo_cast(
            build_manbo_cv_entries({"cvRespList": primary_rows}), include_narrators=bool(override_main),
        )
    preserve_main_cvs = False
    review_required = False
    cv_source = "manual"
    if override_main:
        indexed = {legacy_id(entry["cv_id"]): entry for entry in [*entries, *primary_entries]}
        extras = override_main.get("extras") or {}
        main_entries = []
        for cv_id in override_main.get("ids") or []:
            if cv_id in indexed:
                main_entries.append(indexed[cv_id])
                continue
            extra = extras.get(legacy_id(cv_id))
            if extra:
                main_entries.append(
                    {
                        "index": len(main_entries),
                        "cv_id": legacy_id(cv_id),
                        "display_name": normalize(extra.get("display_name")),
                        "role_name": normalize(extra.get("role_name")),
                        "raw_role_name": normalize(extra.get("role_name")),
                    }
                )
    elif manual_unknown_main_cv:
        preserve_main_cvs = True
    elif primary_entries:
        main_entries = primary_entries
        cv_source = "api_main"
    else:
        review_required = True
        preserve_main_cvs = bool(manbo_main_cv_entries(record))
        cv_source = "preserved" if preserve_main_cvs else "legacy"
        if not preserve_main_cvs:
            # Temporary fallback for a new drama: up to two actors, regardless of genre.
            main_entries = _select_manbo_cast(entries)[:2]
    override = MANBO_CATALOG_OVERRIDES.get(normalize(record.get("normalizedName") or record.get("name") or data.get("title")))
    if override is not None:
        final_catalog = int(override["catalog"])
        catalog_name = normalize_manbo_catalog_name(override["catalogName"])
    else:
        final_catalog = None if catalog in (None, "") else int(catalog)
        default_catalog_name = MANBO_CATALOG_NAME_BY_ID.get(int(final_catalog), "") if final_catalog is not None else ""
        catalog_name = normalize_manbo_catalog_name(category_resp.get("name") or default_catalog_name)

    updated = dict(record)
    updated["name"] = normalize(data.get("title") or record.get("name"))
    remote_cover = next((normalize(data.get(field)) for field in MANBO_COVER_FIELDS if normalize(data.get(field))), "")
    updated["cover"] = remote_cover or normalize(record.get("cover"))
    updated["normalizedName"] = normalize(record.get("normalizedName") or updated["name"]).casefold()
    updated["catalog"] = final_catalog
    updated["catalogName"] = catalog_name
    updated["type"] = drama_type
    updated["genre"] = GENRE_BY_TYPE.get(drama_type, "")
    if not preserve_main_cvs:
        updated["mainCvIds"] = [legacy_id(entry["cv_id"]) for entry in main_entries]
        updated["mainCvNicknames"] = [entry["display_name"] for entry in main_entries]
        updated["mainCvNames"] = [
            normalize((manbo_cv_name_map or {}).get(cv_id)) or updated["mainCvNicknames"][idx]
            for idx, cv_id in enumerate(updated["mainCvIds"])
        ]
        updated["mainCvRoleNames"] = [entry["role_name"] for entry in main_entries]
        updated.pop("mainCvMissevanIds", None)
    if manual_unknown_main_cv and not override_main:
        updated["mainCvIds"] = []
        updated["mainCvNicknames"] = [UNKNOWN_MAIN_CV_MARKER]
        updated["mainCvNames"] = [UNKNOWN_MAIN_CV_MARKER]
        updated["mainCvRoleNames"] = []
    updated["mainCvReviewRequired"] = review_required
    updated["mainCvSource"] = cv_source
    updated["createTime"] = pick_first_episode_month(data.get("setRespList") or [], title_key="setTitle", time_key="createTime", milliseconds=True)
    if not normalize(record.get("author")):
        updated["author"] = extract_manbo_author(data.get("desc"))
    drama_id = str(updated.get("dramaId") or record.get("dramaId") or "").strip()
    pricing_category = classify_manbo_pricing(payload or {})
    updated["needpay"] = drama_id in MANBO_PRICING_EXCLUSIONS or pricing_category not in {"free", "100_redbean"}
    updated["vipFree"] = manbo_vip_free_from_payload(payload)
    updated = apply_manbo_record_field_overrides(updated)
    if cv_source != "legacy":
        return updated
    return apply_manbo_intro_cv_fallback(
        updated, data.get("desc"), combined_map=combined_map if combined_map is not None else {}, search_cv=search_cv,
        generated_cv_id_allocator=generated_cv_id_allocator,
    )


def manbo_vip_free_from_payload(payload: dict) -> int:
    data = (payload or {}).get("data") or {}
    return safe_int(data.get("vipFree"))


def finalize_manbo_records(records: list[dict]) -> None:
    for record in records:
        record.update(apply_manbo_record_field_overrides(record))
        catalog_name = normalize_manbo_catalog_name(record.get("catalogName"))
        if not catalog_name and record.get("catalog") not in (None, ""):
            record["catalogName"] = normalize_manbo_catalog_name(MANBO_CATALOG_NAME_BY_ID.get(int(record["catalog"]), ""))
        elif catalog_name:
            record["catalogName"] = catalog_name
    finalize_series_titles(records, title_key="name", catalog_key="catalog", catalog_name_key="catalogName", output_key="seriesTitle")


def refresh_manbo(
    *, target_drama_ids: set[str] | None = None, force: bool = True, all_age_only: bool = False,
    generated_cv_id_allocator=None,
) -> dict:
    info = load_json(MANBO_INFO_PATH, {"version": 1, "updatedAt": None, "records": []})
    records = info.get("records", [])
    cache = load_cache(MANBO_COUNTS_PATH)
    manbo_cv_name_map = build_manbo_cv_name_map()
    combined_map = load_combined_map()
    intro_updated_ids: set[str] = set()
    cv_search_cache: dict[str, dict | None] = {}
    missevan_requester = None

    def search_intro_cv(name: str) -> dict | None:
        nonlocal missevan_requester
        key = normalize_match(name)
        if key not in cv_search_cache:
            found = search_manbo_cv(name)
            if found is None:
                if missevan_requester is None:
                    missevan_requester = MissevanRequester()
                missevan_found = search_missevan_cv(name, missevan_requester)
                if missevan_found is not None:
                    found = {"missevanCvId": missevan_found["cv_id"]}
            cv_search_cache[key] = found
        return cv_search_cache[key]
    unknown_catalogs: set[int] = set()
    missing_catalog = 0
    processed = 0
    skipped = 0
    rejected: list[dict[str, str]] = []
    rejected_ids: set[str] = set()

    for idx, record in enumerate(records, start=1):
        drama_id = str(record.get("dramaId") or "").strip()
        if not drama_id or is_excluded_drama("manbo", drama_id):
            continue
        if target_drama_ids is not None and drama_id not in target_drama_ids:
            continue
        if all_age_only and int(record.get("type") or 0) != 3:
            continue
        cached = (cache.get("counts") or {}).get(drama_id) or {}
        if (
            not force
            and "catalog" in record
            and "catalogName" in record
            and "createTime" in record
            and record.get("mainCvIds") is not None
            and record.get("mainCvNames") is not None
            and "author" in record
            and "needpay" in record
            and "vipFree" in record
            and cached.get("view_count") is not None
        ):
            skipped += 1
            continue

        payload = request_manbo_json(f"https://www.kilamanbo.world/web_manbo/dramaDetail?dramaId={drama_id}")
        data = payload.get("data") if isinstance(payload, dict) else None
        remote_title = normalize((data or {}).get("title")) if isinstance(data, dict) else ""
        remote_catalog = (data or {}).get("catelog") if isinstance(data, dict) else None
        if remote_catalog is None and isinstance(data, dict):
            remote_catalog = data.get("category")
        if isinstance(data, dict) and is_blocked_manbo_producer(data):
            rejected.append({"dramaId": drama_id, "reason": "blocked producer"})
            rejected_ids.add(drama_id)
            cache.get("counts", {}).pop(drama_id, None)
            print(f"[漫播] rejected ID={drama_id}: blocked producer")
            continue
        if not isinstance(data, dict) or not remote_title or not is_target_catalog("manbo", remote_catalog):
            if not isinstance(data, dict):
                reason = "missing data"
            elif not remote_title:
                reason = "empty title"
            else:
                reason = f"non-target catalog={remote_catalog}"
            rejected.append({"dramaId": drama_id, "reason": reason})
            is_placeholder = not normalize(record.get("name"))
            if is_placeholder:
                rejected_ids.add(drama_id)
                cache.get("counts", {}).pop(drama_id, None)
                print(f"[漫播] rejected ID={drama_id}: {reason}")
            else:
                print(f"[漫播] WARN existing record rejected by current detail ID={drama_id}: {reason}")
            continue
        updated = build_manbo_record(record, payload, manbo_cv_name_map,
                                     combined_map=combined_map, search_cv=search_intro_cv,
                                     generated_cv_id_allocator=generated_cv_id_allocator)
        if "mainCvMissevanIds" in updated:
            intro_updated_ids.add(drama_id)
        if updated.get("catalog") is None:
            missing_catalog += 1
        elif int(updated["catalog"]) not in set(MANBO_CATALOG_NAME_BY_ID):
            unknown_catalogs.add(int(updated["catalog"]))
        cache["counts"][drama_id] = {
            "name": normalize(data.get("title") or updated.get("name")),
            "view_count": None if data.get("watchCount") is None else int(data["watchCount"]),
            "fetched_at": utc_now(),
        }
        records[idx - 1] = updated
        processed += 1
        if processed % 25 == 0:
            finalize_manbo_records(records)
            info["updatedAt"] = utc_now()
            save_json(MANBO_INFO_PATH, info)
            save_cache(MANBO_COUNTS_PATH, cache)

    if rejected_ids:
        records[:] = [record for record in records if str(record.get("dramaId") or "") not in rejected_ids]
    finalize_manbo_records(records)
    info["updatedAt"] = utc_now()
    save_json(MANBO_INFO_PATH, info)
    save_cache(MANBO_COUNTS_PATH, cache)
    map_stats = {}
    if intro_updated_ids:
        map_stats = update_combined_cvid_map({}, info, missevan_drama_ids=set(), manbo_drama_ids=intro_updated_ids)
    return {
        "processed": processed,
        "skipped": skipped,
        "unknown_catalogs": sorted(unknown_catalogs),
        "missing_catalog": missing_catalog,
        "rejected": rejected,
        "blocked_producer_ids": sorted(item["dramaId"] for item in rejected if item["reason"] == "blocked producer"),
        "manbo_generated_replacements": map_stats.get("manbo_generated_replacements", {}),
    }


def upsert_manbo_drama_ids(drama_ids: list[str], *, force: bool = True, generated_cv_id_allocator=None) -> dict:
    excluded = [str(value) for value in drama_ids if is_excluded_drama("manbo", value)]
    if excluded:
        raise ValueError(f"Excluded 漫播 dramaIds: {', '.join(excluded)}")
    invalid_ids = [str(item) for item in drama_ids if not is_numeric_drama_id(item)]
    if invalid_ids:
        raise ValueError(f"Invalid 漫播 dramaId (ASCII digits required): {', '.join(invalid_ids)}")
    info = load_json(MANBO_INFO_PATH, {"version": 1, "updatedAt": None, "records": []})
    records = info.setdefault("records", [])
    existing = {str(item.get("dramaId") or "") for item in records}
    for drama_id in drama_ids:
        if str(drama_id) not in existing:
            records.append(
                {
                    "dramaId": str(drama_id),
                    "name": "",
                    "normalizedName": "",
                    "aliases": [],
                    "cover": "",
                    "author": "",
                    "mainCvNames": [],
                }
            )
    save_json(MANBO_INFO_PATH, info)
    return refresh_manbo(target_drama_ids={str(item) for item in drama_ids}, force=force,
                         generated_cv_id_allocator=generated_cv_id_allocator)


def fix_chennianliegou(conn: sqlite3.Connection) -> None:
    missevan_cache = load_cache(MISSEVAN_COUNTS_PATH).get("counts", {})
    total = int((missevan_cache.get("61128") or {}).get("view_count") or 0) + int((missevan_cache.get("73251") or {}).get("view_count") or 0)
    conn.execute(
        """
        UPDATE cv_works
        SET dramaids_text = '61128,73251',
            total_play_count = ?
        WHERE platform = '猫耳' AND title = '陈年烈苟' AND cv_name IN ('苏尚卿', '凌飞')
        """,
        (total,),
    )


def refresh_sqlite_from_caches() -> None:
    missevan_counts = load_cache(MISSEVAN_COUNTS_PATH).get("counts", {})
    manbo_counts = load_cache(MANBO_COUNTS_PATH).get("counts", {})

    conn = sqlite3.connect(SQLITE_PATH)
    conn.row_factory = sqlite3.Row
    fix_chennianliegou(conn)
    rows = conn.execute("SELECT id, dramaids_text, platform FROM cv_works").fetchall()
    for row in rows:
        drama_ids = [did for did in split_csv(row["dramaids_text"]) if did not in MISSEVAN_BLOCKLIST]
        count_map = missevan_counts if row["platform"] == "猫耳" else manbo_counts
        total = 0
        missing = False
        for did in drama_ids:
            item = count_map.get(did)
            if not item or item.get("view_count") is None:
                missing = True
                break
            total += int(item["view_count"])
        dramaids_text = ",".join(drama_ids)
        conn.execute(
            "UPDATE cv_works SET dramaids_text = ?, total_play_count = ? WHERE id = ?",
            (dramaids_text, None if missing and drama_ids else total, row["id"]),
        )

    conn.execute("DELETE FROM work_drama_ids")
    fresh_rows = conn.execute("SELECT id, dramaids_text FROM cv_works").fetchall()
    for row in fresh_rows:
        for drama_id in split_csv(row["dramaids_text"]):
            conn.execute("INSERT INTO work_drama_ids(work_id, drama_id) VALUES (?, ?)", (row["id"], drama_id))
    conn.commit()
    conn.close()


def export_sqlite_to_workbook() -> None:
    from export_sqlite_to_workbook import build_workbook

    build_workbook()


def main() -> int:
    try:
        missevan_stats = refresh_missevan(force=True, all_age_only=True)
    except RuntimeError:
        print("Hit 418 while refreshing 猫耳 metadata. Progress has been saved.")
        return 2

    manbo_stats = refresh_manbo(force=True, all_age_only=True)
    refresh_sqlite_from_caches()
    export_sqlite_to_workbook()

    print("猫耳 seasons refreshed:", missevan_stats["processed"])
    print("猫耳 seasons skipped:", missevan_stats["skipped"])
    print("猫耳 seasons archived:", missevan_stats["archived"])
    print("猫耳 seasons failed:", missevan_stats.get("failed", 0))
    print("猫耳 missing catalog:", missevan_stats["missing_catalog"])
    print("猫耳 unknown catalogs:", missevan_stats["unknown_catalogs"])
    print("猫耳 requests:", missevan_stats["request_count"])
    print("猫耳 recent backoff seconds:", missevan_stats["last_backoff_seconds"])
    print("漫播 records refreshed:", manbo_stats["processed"])
    print("漫播 records skipped:", manbo_stats["skipped"])
    print("漫播 missing catalog:", manbo_stats["missing_catalog"])
    print("漫播 unknown catalogs:", manbo_stats["unknown_catalogs"])
    print("Created:", MERGED_PATH.name)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
