"""Title matching and candidate identity checks."""

from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
from functools import lru_cache
from typing import Any

_NON_ALNUM_ZH = re.compile(r"[^a-z0-9\u4e00-\u9fff]+")
_PART_WORD_RE = re.compile(r"(?i)\b(?:part|vol\.?|volume|chapter|episode)\b")
_PART_NUM_RE = re.compile(r"(?i)\b(?:part|vol\.?|volume|chapter|episode)[.\s_-]*(?:[0-9]+|[ivx]+)\b")


def canonical_item_title(item: sqlite3.Row | dict[str, Any]) -> str:
    return str(item["tmdb_title"] or item["chinese_title"] or item["original_title"])


def canonical_item_original_title(item: sqlite3.Row | dict[str, Any]) -> str:
    return str(item["tmdb_original_title"] or item["original_title"])


def canonical_item_year(item: sqlite3.Row | dict[str, Any]) -> int | None:
    value = item["tmdb_year"] or item["year"]
    return int(value) if value else None


def normalized_title_key(title: str) -> str:
    """统一标题归一化：去除标点/空白后小写折叠（审计 2-6）。"""
    return _NON_ALNUM_ZH.sub("", str(title or "").casefold())


def item_identity_keys(value: dict[str, Any]) -> list[tuple[str, str]]:
    """影片身份键（imdb/tmdb/title+year），全仓统一归一化规则（审计 2-6）。"""
    keys: list[tuple[str, str]] = []
    if value.get("imdb_id"):
        keys.append(("imdb", str(value["imdb_id"]).casefold()))
    for field in ("tmdb_id", "source_tmdb_id"):
        if value.get(field):
            keys.append(("tmdb", str(value[field])))
    normalized_title = normalized_title_key(value.get("original_title"))
    if normalized_title:
        keys.append(("title", f"{normalized_title}:{value.get('year') or ''}"))
    return keys


def fold_accents(value: Any) -> str:
    """去掉字母上的重音（Cléo → Cleo、À bout → A bout），种子标题多用不带重音的写法。"""
    text = str(value or "")
    if text.isascii():
        return text
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(char for char in decomposed if not unicodedata.combining(char))


def normalized_title_text(value: Any) -> str:
    return _NON_ALNUM_ZH.sub("", fold_accents(value).casefold())


def title_tokens(value: Any) -> set[str]:
    return {
        token for token in _NON_ALNUM_ZH.sub(" ", fold_accents(value).casefold()).split()
        if len(token) > 1 or token.isdigit()
    }


def meaningful_title(value: Any) -> bool:
    """去掉标点与无法比对的文字（如片假名）后还剩非纯数字的内容才算片名，“シークレット・サンシャイン：2007”只剩 2007，不算。"""
    normalized = normalized_title_text(value)
    return bool(normalized) and not normalized.isdigit()


def item_title_variants(item: sqlite3.Row | dict[str, Any]) -> list[str | None]:
    """比对种子标题时认可的片名：TMDB 中文名与原名、导入原名、中文名，以及 TMDB 的其他译名（如 8½ 的 Eight and a Half）。"""
    identity = dict(item)
    variants: list[str | None] = [
        identity.get("tmdb_original_title"), identity.get("tmdb_title"),
        identity.get("original_title"), identity.get("chinese_title"),
    ]
    try:
        alternatives = json.loads(identity.get("tmdb_alt_titles_json") or "[]")
    except (TypeError, ValueError):
        alternatives = []
    if isinstance(alternatives, list):
        variants.extend(str(title) for title in alternatives if isinstance(title, str))
    return variants


# 合集只认明确的写法：三部曲、套装、“某某电影合集”、年份区间（1972-1990）与中文的合集 / 三部曲 / 全集。
# Criterion Collection（CC 标准收藏版）、REPACK 与中文介绍里的“作品系列”都是单片，不算合集。
COLLECTION_PATTERN = re.compile(
    r"(?i)(?<![a-z])(?:trilogy|quadrilogy|duology|anthology)(?![a-z])"
    r"|(?<![a-z])box[ ._-]*set(?![a-z])"
    r"|(?<![a-z])(?:films?|movies?)[ ._-]+collection(?![a-z])"
    r"|(?<![a-z])complete[ ._-]+(?:collection|series|films?|movies?)(?![a-z])"
    r"|(?<!\d)(?:19|20)\d{2}[ ._]*[-–~][ ._]*(?:19|20)\d{2}(?!\d)"
    r"|合集|三部曲|四部曲|全集"
)


def is_collection_title(torrent_title: str) -> bool:
    return bool(COLLECTION_PATTERN.search(torrent_title))


TITLE_STOP_WORDS = {
    "a", "an", "and", "at", "by", "da", "das", "de", "del", "der", "die", "di", "dos",
    "for", "from", "in", "la", "le", "les", "of", "on", "or", "the", "to", "un", "una",
    "upon", "with", "once", "time",
}


def informative_title_tokens(value: Any) -> set[str]:
    return title_tokens(value) - TITLE_STOP_WORDS


YEAR_PATTERN = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")


def item_years(item: sqlite3.Row | dict[str, Any], media: dict[str, Any] | None = None) -> set[int]:
    """影片可能的年份：TMDB 年份与片单来源年份。两者常差一年（首映与上映地区不同，如卡萨布兰卡 1942 / 1943）。"""
    identity = dict(item)
    values = (media or {}).get("year"), identity.get("tmdb_year"), identity.get("year")
    return {int(str(value)[:4]) for value in values if value and str(value)[:4].isdigit()}


def year_conflict(target_years: set[int], torrent_title: str) -> str | None:
    """资源标题里的年份与影片年份相差超过一年时返回冲突说明；标题不含年份不算冲突。"""
    years = {int(value) for value in YEAR_PATTERN.findall(torrent_title)}
    if not target_years or not years:
        return None
    if any(abs(year - target) <= 1 for year in years for target in target_years):
        return None
    targets = " / ".join(str(year) for year in sorted(target_years))
    return f"年份不匹配：目标 {targets}，资源包含 {', '.join(str(year) for year in sorted(years))}"


def _torrent_year_conflicts(item: sqlite3.Row | dict[str, Any], torrent_title: str) -> bool:
    return year_conflict(item_years(item), torrent_title) is not None


@lru_cache(maxsize=4096)
def _torrent_features(torrent_title: str) -> tuple[str, frozenset[str], tuple[int, ...]]:
    folded = fold_accents(torrent_title).casefold()
    candidate = _NON_ALNUM_ZH.sub("", folded)
    tokens = frozenset(t for t in _NON_ALNUM_ZH.sub(" ", folded).split() if len(t) > 1 or t.isdigit())
    years = tuple(int(y) for y in YEAR_PATTERN.findall(torrent_title))
    return candidate, tokens, years


def _bounded_find(haystack: str, needle: str) -> bool:
    """Equivalent to re.search(rf'(?<![a-z0-9]){re.escape(needle)}(?![a-z])', haystack) with zero regex compile."""
    nlen = len(needle)
    hlen = len(haystack)
    pos = haystack.find(needle)
    while pos != -1:
        left_ok = pos == 0 or not ("a" <= haystack[pos - 1] <= "z" or "0" <= haystack[pos - 1] <= "9")
        end = pos + nlen
        right_ok = end == hlen or not ("a" <= haystack[end] <= "z")
        if left_ok and right_ok:
            return True
        pos = haystack.find(needle, pos + 1)
    return False


@lru_cache(maxsize=4096)
def _variant_profile(
    t_orig: str, t_zh: str, orig: str, zh: str, alt_json: str, y1: Any, y2: Any,
) -> tuple[tuple[int, ...], tuple[tuple[str, frozenset[str], frozenset[str], bool], ...]]:
    yrs: list[int] = []
    for v in (y1, y2):
        if v:
            s = str(v)[:4]
            if s.isdigit():
                iv = int(s)
                if iv not in yrs:
                    yrs.append(iv)
    variants: list[str] = [v for v in (t_orig, t_zh, orig, zh) if v]
    if alt_json and alt_json != "[]":
        try:
            alts = json.loads(alt_json)
            if isinstance(alts, list):
                variants.extend(a for a in alts if isinstance(a, str) and a)
        except (TypeError, ValueError):
            pass
    compiled: list[tuple[str, frozenset[str], frozenset[str], bool]] = []
    seen: set[str] = set()
    for v in variants:
        if v in seen:
            continue
        seen.add(v)
        folded = fold_accents(v).casefold()
        norm = _NON_ALNUM_ZH.sub("", folded)
        if not norm or norm.isdigit():
            continue
        all_toks = frozenset(t for t in _NON_ALNUM_ZH.sub(" ", folded).split() if len(t) > 1 or t.isdigit())
        info_toks = all_toks - TITLE_STOP_WORDS
        has_digit = any(t.isdigit() for t in info_toks)
        compiled.append((norm, info_toks, all_toks, has_digit))
    return tuple(yrs), tuple(compiled)


def _item_profile(item: sqlite3.Row | dict[str, Any]) -> tuple[tuple[int, ...], tuple[tuple[str, frozenset[str], frozenset[str], bool], ...]]:
    g = item.get if isinstance(item, dict) else lambda k, d=None: item[k] if k in item.keys() else d
    return _variant_profile(
        str(g("tmdb_original_title") or ""),
        str(g("tmdb_title") or ""),
        str(g("original_title") or ""),
        str(g("chinese_title") or ""),
        str(g("tmdb_alt_titles_json") or ""),
        g("tmdb_year"),
        g("year"),
    )


def _years_conflict_fast(target_years: tuple[int, ...], cand_years: tuple[int, ...]) -> bool:
    if not target_years or not cand_years:
        return False
    for cy in cand_years:
        for ty in target_years:
            if -1 <= cy - ty <= 1:
                return False
    return True


def strict_torrent_matches_item(item: sqlite3.Row | dict[str, Any], torrent_title: str) -> bool:
    """Require a meaningful title token so shared words cannot identify another movie."""
    candidate, candidate_tokens, cand_years = _torrent_features(torrent_title)
    if not candidate or not candidate_tokens:
        return False
    target_years, variants = _item_profile(item)
    if _years_conflict_fast(target_years, cand_years):
        return False
    for norm, info_toks, _all_toks, has_digit in variants:
        if info_toks and info_toks <= candidate_tokens:
            return True
        if norm in candidate and (not info_toks or not has_digit) and _bounded_find(candidate, norm):
            return True
    return False


def torrent_matches_item(item: sqlite3.Row | dict[str, Any], torrent_title: str) -> bool:
    candidate, candidate_tokens, cand_years = _torrent_features(torrent_title)
    if not candidate:
        return False
    target_years, variants = _item_profile(item)
    if _years_conflict_fast(target_years, cand_years):
        return False
    for norm, _info_toks, all_toks, _has_digit in variants:
        if all_toks and all_toks <= candidate_tokens:
            return True
        if norm in candidate and (not all_toks or not any(t.isdigit() for t in all_toks)) and _bounded_find(candidate, norm):
            return True
    return False


class TitleIndex:
    """Inverted token index over playlist items for O(1) candidate lookup during external torrent matching."""

    def __init__(self, items: list[dict[str, Any]]) -> None:
        self._by_token: dict[str, list[dict[str, Any]]] = {}
        self._fallback: list[dict[str, Any]] = []
        for item in items:
            _, variants = _item_profile(item)
            indexed = False
            for norm, info_toks, _all_toks, _has_digit in variants:
                if info_toks:
                    anchor = max(info_toks, key=len)
                    self._by_token.setdefault(anchor, []).append(item)
                    indexed = True
                elif norm:
                    self._fallback.append(item)
                    indexed = True
            if not indexed and variants:
                self._fallback.append(item)

    def match_strict(self, torrent_title: str) -> list[dict[str, Any]]:
        candidate, tokens, _ = _torrent_features(torrent_title)
        if not candidate or not tokens:
            return []
        seen: set[int] = set()
        hits: list[dict[str, Any]] = []
        by_tok = self._by_token
        for tok in tokens:
            bucket = by_tok.get(tok)
            if not bucket:
                continue
            for item in bucket:
                iid = int(item["id"])
                if iid not in seen:
                    seen.add(iid)
                    if strict_torrent_matches_item(item, torrent_title):
                        hits.append(item)
        for item in self._fallback:
            iid = int(item["id"])
            if iid not in seen:
                seen.add(iid)
                if strict_torrent_matches_item(item, torrent_title):
                    hits.append(item)
        return hits


def candidate_identity(
    item: sqlite3.Row | dict[str, Any], media: dict[str, Any], torrent_title: str, torrent_imdb: str | None = None,
) -> tuple[bool, str | None]:
    """资源是否就是目标影片。站点行带 IMDb 编号时以编号为准：不一致直接排除，一致则不再比对年份与片名。"""
    keys = item.keys() if hasattr(item, "keys") else ()
    target_imdb = str(
        media.get("imdb_id") or (item["tmdb_imdb_id"] if "tmdb_imdb_id" in keys else None)
        or (item["imdb_id"] if "imdb_id" in keys else None) or ""
    ).strip().lower()
    torrent_imdb = str(torrent_imdb or "").strip().lower()
    is_collection = is_collection_title(torrent_title)
    if target_imdb and torrent_imdb:
        if torrent_imdb != target_imdb:
            return False, f"IMDb 编号不匹配：目标 {target_imdb}，资源为 {torrent_imdb}"
        # 合集常带第一部的 IMDb 编号（如“教父 I-III 合集”），编号一致也要排除。
        return (False, "疑似合集或系列资源") if is_collection else (True, None)
    conflict = year_conflict(item_years(item, media), torrent_title)
    if conflict:
        return False, conflict
    if is_collection:
        return False, "疑似合集或系列资源"
    # 续集/分卷拦截：仅当目标片名本身不含序号词时生效，
    # 避免“The Godfather Part II”这类正式片名被自己的种子标题拦截。
    target_text = " ".join(str(item[key] or "") for key in ("tmdb_original_title", "tmdb_title", "original_title", "chinese_title"))
    if not _PART_WORD_RE.search(target_text):
        if _PART_NUM_RE.search(torrent_title):
            return False, "疑似续集或分卷资源"
    if not strict_torrent_matches_item(item, torrent_title):
        return False, "片名不匹配：资源片名与目标影片不一致"
    return True, None


def normalized_download_name(value: Any) -> str:
    return _NON_ALNUM_ZH.sub("", str(value or "").casefold())


def is_transmission_downloading(torrent: dict[str, Any]) -> bool:
    status = torrent.get("status")
    try:
        status_value = int(status)
    except (TypeError, ValueError):
        status_value = -1
    try:
        percent_done = float(torrent.get("percentDone") or 0)
    except (TypeError, ValueError):
        percent_done = 0
    return status_value in {1, 2, 3, 4} and percent_done < 1
