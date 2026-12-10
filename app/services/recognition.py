"""TMDB recognition and candidate policy analysis helpers."""
from __future__ import annotations
import json
import re
from typing import Any
import httpx
from ..candidate_policy import analyze as analyze_policy_candidate
from ..clients import AIRecognitionClient, TMDBClient
from ..config import settings
from ..database import connect
from ..domain.titles import meaningful_title, normalized_title_text
from ..logs import event_logger
from ..security import safe_error
from ..util import to_int, utc_now
TMDB_POSTER_PATH = re.compile(r"/[A-Za-z0-9_-]{1,120}\.(?:jpg|jpeg|png|webp)")
LOCALIZED_FIELDS = ("title", "original_title", "release_date", "poster_path", "original_language", "overview")
HAN = re.compile(r"[\u4e00-\u9fff]")
ZH_REGION_ORDER = ("CN", "SG", "HK", "TW")
MAX_ALT_TITLES = 20
MAX_OVERVIEW_CHARS = 600
def analyze_candidate(
    title: str, index: int, config: dict[str, str], torrent: dict[str, Any] | None = None, policy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if policy is None:
        try:
            policy = json.loads(config.get("candidate_policy") or "{}")
        except (TypeError, json.JSONDecodeError):
            policy = {}
    return analyze_policy_candidate(title, index, policy, torrent)
def extract_contexts(response: Any) -> list[dict[str, Any]]:
    data = response.get("data", response.get("result", [])) if isinstance(response, dict) else response
    if isinstance(data, dict):
        data = data.get("contexts", data.get("items", []))
    return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []
def extract_pair(context: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any]] | None:
    media = context.get("media_info") or context.get("media")
    torrent = context.get("torrent_info") or context.get("torrent")
    if isinstance(torrent, dict):
        return media if isinstance(media, dict) else None, torrent
    return (None, context) if any(context.get(k) for k in ("enclosure", "download_url", "magnet")) else None
def is_year_close(item_year: str | None, target_year: str | None, tolerance: int = 1) -> bool:
    if not item_year or not target_year:
        return True
    try:
        return abs(int(item_year) - int(target_year)) <= tolerance
    except ValueError:
        return False
def _normalized(value: Any) -> str:
    return re.sub(r"[^\w]+", " ", str(value or "").lower()).strip()
def _main_title(value: Any) -> str:
    return _normalized(re.split(r"[:：]|\s+[-–—]\s+", str(value or ""), maxsplit=1)[0])
def _names(item: dict[str, Any]) -> set[str]:
    return {_normalized(n) for n in (item.get("title"), item.get("original_title")) if n} - {""}
def _year(item: dict[str, Any]) -> str:
    return str(item.get("release_date") or "")[:4]
def _title_overlaps(query: str, item: dict[str, Any]) -> bool:
    q_main = _main_title(query)
    for name in (item.get("title"), item.get("original_title")):
        if not name:
            continue
        if q_main and q_main == _main_title(name):
            return True
        shorter, longer = sorted((_normalized(query).split(), _normalized(name).split()), key=len)
        if shorter and len(shorter) / len(longer) >= 0.6 and f" {' '.join(shorter)} " in f" {' '.join(longer)} ":
            return True
    return False
def _most_voted(items: list[dict[str, Any]]) -> dict[str, Any] | None:
    return max(items, key=lambda x: (to_int(x.get("vote_count")), float(x.get("popularity") or 0))) if items else None
def select_tmdb_match(options: list[dict[str, Any]], title: str, year: int | None) -> dict[str, Any] | None:
    if not options:
        return None
    normalized, year_str = _normalized(title), str(year) if year else None
    exact = [item for item in options if normalized and normalized in _names(item)]
    if match := _most_voted([item for item in exact if not year_str or _year(item) == year_str]):
        return match
    if not year_str:
        return None
    for pool in (
        [item for item in exact if is_year_close(_year(item), year_str, 1)],
        [item for item in options if _year(item) == year_str and _title_overlaps(title, item)],
    ):
        if match := _most_voted(pool):
            return match
    first, close = options[0], [item for item in options if is_year_close(_year(item), year_str, 1)]
    first_year, orig_lang = _year(first), str(first.get("original_language") or "").lower()
    if first_year and first in close and ((orig_lang and orig_lang != "en" and first_year == year_str) or len(close) == 1):
        return first
    return None
async def recognize_movie(
    title: str, year: int | None, imdb_id: str | None = None, tmdb_id: int | None = None,
) -> dict[str, Any] | None:
    tmdb = TMDBClient()
    async def enriched(match: dict[str, Any] | None, matched_by: str = "title") -> dict[str, Any] | None:
        if not match:
            return None
        result = {**(await localize_media(match)), "matched_by": matched_by}
        resolved_imdb = imdb_id or result.get("imdb_id")
        if not resolved_imdb and result.get("id"):
            try:
                resolved_imdb = (await tmdb.movie_external_ids(int(result["id"]))).get("imdb_id")
            except Exception:
                resolved_imdb = None
        result["imdb_id"] = resolved_imdb
        return result
    if imdb_id:
        found = await tmdb.find_by_imdb(imdb_id)
        trusted = [item for item in found if not year or is_year_close(_year(item), str(year), 1)]
        if match := (trusted[0] if trusted else select_tmdb_match(found, title, year)):
            return await enriched(match, "imdb")
    if tmdb_id:
        try:
            details = await tmdb.movie_details(int(tmdb_id))
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
            details = {}
        if details.get("id"):
            return await enriched({**details, "imdb_id": imdb_id or details.get("imdb_id")}, "tmdb")
    options = await tmdb.search_movie(title, year)
    if not options and any(sep in title for sep in (",", "：", ":", " - ")):
        short_title = re.split(r"[,:：]|\s+-\s+", title)[0].strip()
        if len(short_title) >= 2:
            options = await tmdb.search_movie(short_title, year)
    if match := select_tmdb_match(options, title, year):
        return await enriched(match)
    if not str(settings.tmdb_language or "").lower().startswith("en"):
        if match := select_tmdb_match(await tmdb.search_movie(title, year, language="en-US"), title, year):
            try:
                details = await tmdb.movie_details(int(match["id"]))
            except Exception:
                details = {}
            return await enriched({**match, **{k: details[k] for k in LOCALIZED_FIELDS if details.get(k)}})
    suggestion = await AIRecognitionClient().suggest(title, year)
    if not suggestion:
        return None
    s_title = str(suggestion.get("original_title") or suggestion.get("title") or title)
    s_year = suggestion.get("year") or year
    return await enriched(select_tmdb_match(await tmdb.search_movie(s_title, s_year), s_title, s_year))
def has_han(value: Any) -> bool:
    return bool(HAN.search(str(value or "")))
def chinese_title_from_translations(translations: list[dict[str, Any]]) -> str | None:
    found: dict[str, str] = {}
    for entry in translations:
        if str(entry.get("iso_639_1") or "").lower() != "zh":
            continue
        title = str((entry.get("data") or {}).get("title") or "").strip()
        if title and has_han(title):
            found.setdefault(str(entry.get("iso_3166_1") or "").upper(), title)
    return next((found[r] for r in ZH_REGION_ORDER if r in found), next(iter(found.values()), None))
async def localize_media(media: dict[str, Any]) -> dict[str, Any]:
    if not settings.tmdb_api_key or not media.get("id") or has_han(media.get("title")):
        return media
    try:
        title = chinese_title_from_translations(await TMDBClient().movie_translations(to_int(media["id"])))
    except Exception:
        return media
    return {**media, "title": title} if title else media
async def backfill_chinese_titles(limit: int = 15) -> int:
    if not settings.tmdb_api_key:
        return 0
    with connect() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT id,tmdb_id,tmdb_title FROM playlist_items WHERE tmdb_id IS NOT NULL AND tmdb_title_zh_checked_at IS NULL ORDER BY id"
        ).fetchall()]
        conn.executemany("UPDATE playlist_items SET tmdb_title_zh_checked_at=? WHERE id=?", [(utc_now(), r["id"]) for r in rows if has_han(r["tmdb_title"])])
    done = 0
    for row in [r for r in rows if not has_han(r["tmdb_title"])][:limit]:
        try:
            title = chinese_title_from_translations(await TMDBClient().movie_translations(to_int(row["tmdb_id"])))
        except Exception as exc:
            event_logger().warning("localize_title_failed", extra={"stage": "localize", "error": safe_error(exc)})
            continue
        with connect() as conn:
            if title:
                conn.execute("UPDATE playlist_items SET tmdb_title=?,tmdb_title_zh_checked_at=? WHERE id=? AND tmdb_id IS ?", (title, utc_now(), row["id"], row["tmdb_id"]))
                done += 1
            else:
                conn.execute("UPDATE playlist_items SET tmdb_title_zh_checked_at=? WHERE id=?", (utc_now(), row["id"]))
    return done
async def recognize_item(item: Any) -> dict[str, Any] | None:
    row = dict(item)
    source_tmdb_id, imdb_id, source_ref = row.get("source_tmdb_id"), row.get("imdb_id"), str(row.get("source_ref") or "")
    if (not source_tmdb_id or not imdb_id) and source_ref.startswith("letterboxd:"):
        from ..list_sources import PlaylistSourceFetcher
        try:
            found_tmdb, found_imdb = await PlaylistSourceFetcher().letterboxd_film_ids(source_ref.split(":", 1)[1])
        except Exception:
            found_tmdb, found_imdb = None, None
        if found_tmdb or found_imdb:
            source_tmdb_id, imdb_id = source_tmdb_id or found_tmdb, imdb_id or found_imdb
            with connect() as conn:
                conn.execute("UPDATE playlist_items SET source_tmdb_id=COALESCE(source_tmdb_id,?),imdb_id=COALESCE(imdb_id,?) WHERE id=?", (found_tmdb, found_imdb, row["id"]))
    return await recognize_movie(str(row["original_title"]), row.get("year"), imdb_id, source_tmdb_id)
def tmdb_item_values(media: dict[str, Any], fallback_imdb: str | None = None) -> tuple[Any, ...]:
    release_year = str(media.get("release_date") or "")[:4]
    return (
        to_int(media["id"]), str(media.get("title") or "").strip() or None, str(media.get("original_title") or "").strip() or None,
        to_int(release_year) if release_year.isdigit() else None, media.get("imdb_id") or fallback_imdb, utc_now(),
    )
def tmdb_poster_path(media: dict[str, Any]) -> str | None:
    value = str(media.get("poster_path") or "").strip()
    return value if TMDB_POSTER_PATH.fullmatch(value) else None
def tmdb_original_language(media: dict[str, Any]) -> str | None:
    value = str(media.get("original_language") or "").strip().lower()
    return "zh" if value == "cn" else (value if re.fullmatch(r"[a-z]{2}", value) else None)
def tmdb_overview(media: dict[str, Any]) -> str | None:
    text = re.sub(r"\s+", " ", str(media.get("overview") or "")).strip()
    return text[:MAX_OVERVIEW_CHARS] if text else None
def persist_tmdb_item(item_id: int, media: dict[str, Any], fallback_imdb: str | None = None) -> None:
    values = tmdb_item_values(media, fallback_imdb)
    with connect() as conn:
        conn.execute(
            "UPDATE playlist_items SET fanart_poster_url=CASE WHEN tmdb_id IS ? THEN fanart_poster_url ELSE NULL END,"
            "tmdb_alt_titles_json=CASE WHEN tmdb_id IS ? THEN tmdb_alt_titles_json ELSE NULL END,"
            "fanart_backdrop_url=CASE WHEN tmdb_id IS ? THEN fanart_backdrop_url ELSE NULL END,"
            "tmdb_backdrop_path=CASE WHEN tmdb_id IS ? THEN tmdb_backdrop_path ELSE NULL END,"
            "tmdb_overview=COALESCE(?, CASE WHEN tmdb_id IS ? THEN tmdb_overview ELSE NULL END),"
            "tmdb_title_zh_checked_at=CASE WHEN tmdb_id IS ? THEN tmdb_title_zh_checked_at ELSE NULL END,"
            "tmdb_id=?,tmdb_title=?,tmdb_original_title=?,tmdb_year=?,tmdb_imdb_id=?,tmdb_checked_at=?,"
            "tmdb_poster_path=COALESCE(?, tmdb_poster_path),tmdb_original_language=COALESCE(?, tmdb_original_language) WHERE id=?",
            (values[0], values[0], values[0], values[0], tmdb_overview(media), values[0], values[0], *values, tmdb_poster_path(media), tmdb_original_language(media), item_id),
        )
        if not has_han(values[1]):
            conn.execute("UPDATE playlist_items SET tmdb_title_zh_checked_at=NULL WHERE id=?", (item_id,))
def usable_alt_titles(titles: list[str], known: list[Any]) -> list[str]:
    seen, kept = {normalized_title_text(v) for v in known if v}, []
    for title in titles:
        key = normalized_title_text(title)
        if not meaningful_title(title) or key in seen:
            continue
        seen.add(key)
        kept.append(title)
        if len(kept) >= MAX_ALT_TITLES:
            break
    return kept
async def ensure_alt_titles(item: Any) -> Any:
    row = dict(item)
    if not settings.tmdb_api_key or not row.get("tmdb_id") or row.get("tmdb_alt_titles_json") is not None:
        return item
    try:
        titles = await TMDBClient().movie_alternative_titles(to_int(row["tmdb_id"]))
    except Exception:
        return item
    known = [row.get(k) for k in ("tmdb_title", "tmdb_original_title", "original_title", "chinese_title")]
    with connect() as conn:
        conn.execute(
            "UPDATE playlist_items SET tmdb_alt_titles_json=? WHERE id=? AND tmdb_id IS ?",
            (json.dumps(usable_alt_titles(titles, known), ensure_ascii=False), row["id"], row["tmdb_id"]),
        )
        return conn.execute("SELECT * FROM playlist_items WHERE id=?", (row["id"],)).fetchone() or item
