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
YEAR_PATTERN = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")
COLLECTION_PATTERN = re.compile(
    r"(?i)(?<![a-z])(?:trilogy|quadrilogy|duology|anthology)(?![a-z])|(?<![a-z])box[ ._-]*set(?![a-z])"
    r"|(?<![a-z])(?:films?|movies?)[ ._-]+collection(?![a-z])|(?<![a-z])complete[ ._-]+(?:collection|series|films?|movies?)(?![a-z])"
    r"|(?<!\d)(?:19|20)\d{2}[ ._]*[-–~][ ._]*(?:19|20)\d{2}(?!\d)|合集|三部曲|四部曲|全集"
)
TITLE_STOP_WORDS = {
    "a", "an", "and", "at", "by", "da", "das", "de", "del", "der", "die", "di", "dos",
    "for", "from", "in", "la", "le", "les", "of", "on", "or", "the", "to", "un", "una", "upon", "with", "once", "time",
}


def canonical_item_title(item: sqlite3.Row | dict[str, Any]) -> str:
    return str(item["tmdb_title"] or item["chinese_title"] or item["original_title"])


def canonical_item_original_title(item: sqlite3.Row | dict[str, Any]) -> str:
    return str(item["tmdb_original_title"] or item["original_title"])


def canonical_item_year(item: sqlite3.Row | dict[str, Any]) -> int | None:
    return int(v) if (v := item["tmdb_year"] or item["year"]) else None


def normalized_title_key(title: str) -> str:
    return _NON_ALNUM_ZH.sub("", str(title or "").casefold())


def item_identity_keys(value: dict[str, Any]) -> list[tuple[str, str]]:
    keys: list[tuple[str, str]] = []
    if value.get("imdb_id"):
        keys.append(("imdb", str(value["imdb_id"]).casefold()))
    for field in ("tmdb_id", "source_tmdb_id"):
        if value.get(field):
            keys.append(("tmdb", str(value[field])))
    if nt := normalized_title_key(value.get("original_title")):
        keys.append(("title", f"{nt}:{value.get('year') or ''}"))
    return keys


def fold_accents(value: Any) -> str:
    text = str(value or "")
    return text if text.isascii() else "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))


def normalized_title_text(value: Any) -> str:
    return _NON_ALNUM_ZH.sub("", fold_accents(value).casefold())


def title_tokens(value: Any) -> set[str]:
    return {t for t in _NON_ALNUM_ZH.sub(" ", fold_accents(value).casefold()).split() if len(t) > 1 or t.isdigit()}


def meaningful_title(value: Any) -> bool:
    return bool(n := normalized_title_text(value)) and not n.isdigit()


def item_title_variants(item: sqlite3.Row | dict[str, Any]) -> list[str | None]:
    ident = dict(item)
    variants: list[str | None] = [ident.get(k) for k in ("tmdb_original_title", "tmdb_title", "original_title", "chinese_title")]
    try:
        alts = json.loads(ident.get("tmdb_alt_titles_json") or "[]")
    except (TypeError, ValueError):
        alts = []
    if isinstance(alts, list):
        variants.extend(t for t in alts if isinstance(t, str))
    return variants


def is_collection_title(torrent_title: str) -> bool:
    return bool(COLLECTION_PATTERN.search(torrent_title))


def informative_title_tokens(value: Any) -> set[str]:
    return title_tokens(value) - TITLE_STOP_WORDS


def item_years(item: sqlite3.Row | dict[str, Any], media: dict[str, Any] | None = None) -> set[int]:
    ident = dict(item)
    return {int(str(v)[:4]) for v in ((media or {}).get("year"), ident.get("tmdb_year"), ident.get("year")) if v and str(v)[:4].isdigit()}


def year_conflict(target_years: set[int], torrent_title: str) -> str | None:
    years = {int(v) for v in YEAR_PATTERN.findall(torrent_title)}
    if not target_years or not years or any(abs(y - t) <= 1 for y in years for t in target_years):
        return None
    return f"年份不匹配：目标 {' / '.join(str(y) for y in sorted(target_years))}，资源包含 {', '.join(str(y) for y in sorted(years))}"


def _torrent_year_conflicts(item: sqlite3.Row | dict[str, Any], torrent_title: str) -> bool:
    return year_conflict(item_years(item), torrent_title) is not None


@lru_cache(maxsize=4096)
def _torrent_features(torrent_title: str) -> tuple[str, frozenset[str], tuple[int, ...]]:
    folded = fold_accents(torrent_title).casefold()
    return (
        _NON_ALNUM_ZH.sub("", folded),
        frozenset(t for t in _NON_ALNUM_ZH.sub(" ", folded).split() if len(t) > 1 or t.isdigit()),
        tuple(int(y) for y in YEAR_PATTERN.findall(torrent_title)),
    )


def _bounded_find(haystack: str, needle: str) -> bool:
    nlen, hlen, pos = len(needle), len(haystack), haystack.find(needle)
    while pos != -1:
        end = pos + nlen
        if (pos == 0 or not ("a" <= haystack[pos - 1] <= "z" or "0" <= haystack[pos - 1] <= "9")) and (end == hlen or not ("a" <= haystack[end] <= "z")):
            return True
        pos = haystack.find(needle, pos + 1)
    return False


@lru_cache(maxsize=4096)
def _variant_profile(
    t_orig: str, t_zh: str, orig: str, zh: str, alt_json: str, y1: Any, y2: Any,
) -> tuple[tuple[int, ...], tuple[tuple[str, frozenset[str], frozenset[str], bool], ...]]:
    yrs = tuple(dict.fromkeys(int(str(v)[:4]) for v in (y1, y2) if v and str(v)[:4].isdigit()))
    variants = [v for v in (t_orig, t_zh, orig, zh) if v]
    if alt_json and alt_json != "[]":
        try:
            if isinstance((alts := json.loads(alt_json)), list):
                variants.extend(a for a in alts if isinstance(a, str) and a)
        except (TypeError, ValueError):
            pass
    compiled, seen = [], set()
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
        compiled.append((norm, info_toks, all_toks, any(t.isdigit() for t in info_toks)))
    return yrs, tuple(compiled)


def _item_profile(item: sqlite3.Row | dict[str, Any]) -> tuple[tuple[int, ...], tuple[tuple[str, frozenset[str], frozenset[str], bool], ...]]:
    g = item.get if isinstance(item, dict) else lambda k, d=None: item[k] if k in item.keys() else d
    return _variant_profile(str(g("tmdb_original_title") or ""), str(g("tmdb_title") or ""), str(g("original_title") or ""), str(g("chinese_title") or ""), str(g("tmdb_alt_titles_json") or ""), g("tmdb_year"), g("year"))


def _years_conflict_fast(target_years: tuple[int, ...], cand_years: tuple[int, ...]) -> bool:
    return bool(target_years and cand_years) and not any(-1 <= cy - ty <= 1 for cy in cand_years for ty in target_years)


def strict_torrent_matches_item(item: sqlite3.Row | dict[str, Any], torrent_title: str) -> bool:
    candidate, cand_tokens, cand_years = _torrent_features(torrent_title)
    if not candidate or not cand_tokens:
        return False
    target_years, variants = _item_profile(item)
    if _years_conflict_fast(target_years, cand_years):
        return False
    return any((it and it <= cand_tokens) or (norm in candidate and (not it or not hd) and _bounded_find(candidate, norm)) for norm, it, _, hd in variants)


def torrent_matches_item(item: sqlite3.Row | dict[str, Any], torrent_title: str) -> bool:
    candidate, cand_tokens, cand_years = _torrent_features(torrent_title)
    if not candidate:
        return False
    target_years, variants = _item_profile(item)
    if _years_conflict_fast(target_years, cand_years):
        return False
    return any((at and at <= cand_tokens) or (norm in candidate and (not at or not any(t.isdigit() for t in at)) and _bounded_find(candidate, norm)) for norm, _, at, _ in variants)


class TitleIndex:
    def __init__(self, items: list[dict[str, Any]]) -> None:
        self._by_token: dict[str, list[dict[str, Any]]] = {}
        self._fallback: list[dict[str, Any]] = []
        for item in items:
            _, variants = _item_profile(item)
            indexed = False
            for norm, info_toks, _, _ in variants:
                if info_toks:
                    self._by_token.setdefault(max(info_toks, key=len), []).append(item)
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
        for bucket in (*(self._by_token.get(t) for t in tokens), self._fallback):
            for item in bucket or ():
                if (iid := int(item["id"])) not in seen:
                    seen.add(iid)
                    if strict_torrent_matches_item(item, torrent_title):
                        hits.append(item)
        return hits


def candidate_identity(item: sqlite3.Row | dict[str, Any], media: dict[str, Any], torrent_title: str, torrent_imdb: str | None = None) -> tuple[bool, str | None]:
    keys = item.keys() if hasattr(item, "keys") else ()
    target_imdb = str(media.get("imdb_id") or (item["tmdb_imdb_id"] if "tmdb_imdb_id" in keys else None) or (item["imdb_id"] if "imdb_id" in keys else None) or "").strip().lower()
    t_imdb, is_col = str(torrent_imdb or "").strip().lower(), is_collection_title(torrent_title)
    if target_imdb and t_imdb:
        if t_imdb != target_imdb:
            return False, f"IMDb 编号不匹配：目标 {target_imdb}，资源为 {t_imdb}"
        return (False, "疑似合集或系列资源") if is_col else (True, None)
    if conflict := year_conflict(item_years(item, media), torrent_title):
        return False, conflict
    if is_col:
        return False, "疑似合集或系列资源"
    target_text = " ".join(str(item[k] or "") for k in ("tmdb_original_title", "tmdb_title", "original_title", "chinese_title"))
    if not _PART_WORD_RE.search(target_text) and _PART_NUM_RE.search(torrent_title):
        return False, "疑似续集或分卷资源"
    if not strict_torrent_matches_item(item, torrent_title):
        return False, "片名不匹配：资源片名与目标影片不一致"
    return True, None


def normalized_download_name(value: Any) -> str:
    return _NON_ALNUM_ZH.sub("", str(value or "").casefold())


def is_transmission_downloading(torrent: dict[str, Any]) -> bool:
    try:
        st, done = int(torrent.get("status")), float(torrent.get("percentDone") or 0)
    except (TypeError, ValueError):
        return False
    return st in {1, 2, 3, 4} and done < 1
