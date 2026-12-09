"""Candidate presentation for the film detail and pick views."""
from __future__ import annotations
import json
import re
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from functools import lru_cache
from typing import Any
from ..candidate_policy import exclusion_overridable, normalized_policy
from ..database import config_values, db_read_version
from ..domain.releases import cluster_releases
from ..outbound import safe_detail_url
from ..state import raw_candidates
from ..util import promotion_expired, resource_fingerprint, to_int, volume_factor_value
from .films import CANDIDATE_RETENTION_DAYS, current_candidate_tasks
_PUBLISH_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")
_CANDIDATE_ROWS_CACHE: dict[tuple[Any, ...], dict[int, list[dict[str, Any]]]] = {}
@lru_cache(maxsize=1024)
def _decode_meta_json(raw: str) -> dict[str, Any]:
    try:
        return val if isinstance((val := json.loads(raw)), dict) else {}
    except (TypeError, json.JSONDecodeError):
        return {}
@lru_cache(maxsize=256)
def _decode_breakdown_json(raw: str) -> list[Any]:
    try:
        return val if isinstance((val := json.loads(raw)), list) else []
    except (TypeError, json.JSONDecodeError):
        return []
@lru_cache(maxsize=512)
def _publish_date_str(text: str) -> str | None:
    if m := _PUBLISH_DATE_RE.match(text):
        return m.group(1)
    try:
        return parsedate_to_datetime(text).date().isoformat()
    except (TypeError, ValueError, IndexError):
        return None
def publish_date(value: Any) -> str | None:
    if not value:
        return None
    text = value.strip() if type(value) is str else str(value).strip()
    return _publish_date_str(text) if text else None
def is_hit_and_run_meta(meta: dict[str, Any]) -> bool:
    if meta.get("hit_and_run"):
        return True
    return any(str(lb).strip().casefold() in {"hr", "h&r"} for lb in (meta.get("labels") or ()))
def present_candidates(
    rows: list[dict[str, Any]], site_rows: list[dict[str, Any]], *, available_contexts: set[str] | None = None, _site_profiles: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    if not rows:
        return []
    site_profiles = _site_profiles if _site_profiles is not None else {str(r["name"]).lower(): r for r in site_rows}
    result = [dict(r) for r in rows]
    available = available_contexts if available_contexts is not None else raw_candidates.available([str(i["id"]) for i in result])
    by_scope: dict[tuple[int, str], list[dict[str, Any]]] = {}
    for item in result:
        item["detail_url"] = safe_detail_url(raw) if (raw := item.get("detail_url")) else None
        item["context_available"] = str(item["id"]) in available
        raw_meta = item.pop("metadata_json", None)
        meta = item["metadata"] = _decode_meta_json(raw_meta) if (raw_meta and raw_meta != "{}") else {}
        raw_bd = item.get("score_breakdown")
        if not raw_bd or raw_bd == "[]":
            item["score_breakdown"] = []
        elif type(raw_bd) is str:
            item["score_breakdown"] = _decode_breakdown_json(raw_bd)
        if not item.get("resource_key"):
            item["resource_key"] = resource_fingerprint(item["title"], item.get("size"))
        profile = site_profiles.get(sname.lower()) if (sname := item.get("site_name")) else None
        item["site_priority"] = to_int(profile.get("priority") or 100) if profile else 100
        item["site_icon"] = (profile.get("icon_url") or "") if profile else ""
        vf_raw = meta.get("volume_factor")
        factor = item["volume_factor"] = float(vf_raw) if (type(vf_raw) is float or type(vf_raw) is int) else volume_factor_value(vf_raw)
        labels = meta.get("labels") or ()
        is_free = factor == 0 or (bool(labels) and any(str(lb).lower() in ("free", "免费", "freeleech") for lb in labels))
        until = meta.get("promotion_until")
        if is_free and until and promotion_expired(until):
            is_free, until = False, None
        item["is_free"], item["free_until"] = is_free, until if is_free else None
        item["hit_and_run"] = is_hit_and_run_meta(meta)
        by_scope.setdefault((to_int(item["playlist_item_id"]), str(item.get("eligibility") or "eligible")), []).append(item)
    grouped: list[dict[str, Any]] = []
    for scope_items in by_scope.values():
        for options in cluster_releases(scope_items):
            if len(options) > 1:
                top_s = max(to_int(o.get("seeders") or 0) for o in options)
                floor = 3 if top_s < 6 else top_s / 2
                options.sort(key=lambda it: (
                    0 if it["is_free"] and to_int(it.get("seeders") or 0) >= floor else 1,
                    -to_int(it.get("seeders") or 0), it["site_priority"], 0 if it["is_free"] else 1, it["volume_factor"], to_int(it.get("ranking") or 0),
                ))
            primary, site_options, any_sel = options[0], [], 0
            for opt in options:
                any_sel = 1 if opt.get("in_selection", 0) else any_sel
                site_options.append({
                    "id": opt["id"], "site_name": opt.get("site_name"), "seeders": opt.get("seeders"), "size": opt.get("size"),
                    "is_free": opt["is_free"], "free_until": opt["free_until"], "site_priority": opt["site_priority"],
                    "volume_factor": opt["volume_factor"], "labels": opt["metadata"].get("labels", []), "hit_and_run": opt["hit_and_run"],
                    "in_selection": opt.get("in_selection", 0), "context_available": opt["context_available"],
                    "detail_url": opt["detail_url"], "publish_time": opt["metadata"].get("publish_time"),
                    "publish_date": publish_date(opt["metadata"].get("publish_time")), "title": opt["title"],
                })
            vf = primary["volume_factor"]
            flabel = "免费" if vf == 0 else (f"下载 {to_int(vf * 100)}%" if vf < 1 else "普通")
            primary.update({
                "site_count": len(options), "publish_date": site_options[0]["publish_date"], "site_options": site_options,
                "site_selection_reason": f"站点优先级 {primary['site_priority']} · {flabel} · {to_int(primary.get('seeders') or 0)} 做种",
                "in_selection": any_sel,
            })
            grouped.append(primary)
    grouped.sort(key=lambda i: (to_int(i["rank_no"] or 0), to_int(i.get("ranking") or 0)))
    return grouped
def latest_candidate_rows(conn: Any, item_ids: list[int]) -> dict[int, list[dict[str, Any]]]:
    if not item_ids:
        return {}
    cache_key = (db_read_version(conn), tuple(sorted(set(item_ids))))
    if (cached := _CANDIDATE_ROWS_CACHE.get(cache_key)) is not None:
        return cached
    if not (chains := current_candidate_tasks(conn, item_ids)):
        return {}
    chain_sets = {iid: set(tl) for iid, tl in chains.items()}
    all_tids = sorted({tid for tl in chains.values() for tid in tl})
    prev_factory = conn.row_factory
    conn.row_factory = None
    try:
        cur = conn.execute(
            f"SELECT c.*, p.rank_no, p.original_title, p.year, p.chinese_title, p.tmdb_title,p.tmdb_original_title,p.tmdb_year,p.tmdb_imdb_id, "
            f"CASE WHEN sel.candidate_id IS NULL THEN 0 ELSE 1 END AS in_selection, t.upgrade_above AS upgrade_above "
            f"FROM candidates c JOIN playlist_items p ON p.id=c.playlist_item_id LEFT JOIN selection_items sel ON sel.candidate_id=c.id "
            f"LEFT JOIN search_tasks t ON t.id=c.task_id WHERE c.playlist_item_id IN ({','.join('?' for _ in chains)}) "
            f"AND c.task_id IN ({','.join('?' for _ in all_tids)}) ORDER BY c.playlist_item_id, c.ranking",  # nosec B608
            (*chains, *all_tids),
        )
        cols = [d[0] for d in cur.description]
        item_idx, task_idx, rows = cols.index("playlist_item_id"), cols.index("task_id"), cur.fetchall()
    finally:
        conn.row_factory = prev_factory
    grouped: dict[int, list[dict[str, Any]]] = {}
    for row in rows:
        if row[task_idx] in chain_sets[row[item_idx]]:
            grouped.setdefault(row[item_idx], []).append(dict(zip(cols, row)))
    if len(_CANDIDATE_ROWS_CACHE) > 8:
        _CANDIDATE_ROWS_CACHE.clear()
    _CANDIDATE_ROWS_CACHE[cache_key] = grouped
    return grouped
def resolution_order() -> list[str]:
    try:
        raw = json.loads(config_values().get("candidate_policy") or "{}")
    except (TypeError, json.JSONDecodeError):
        raw = {}
    return list(normalized_policy(raw)["resolution_order"])
def candidate_view(
    rows: list[dict[str, Any]], site_rows: list[dict[str, Any]], *, available_contexts: set[str] | None = None,
    res_order: set[str] | None = None, _site_profiles: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if not rows:
        return {"candidates_expire_at": None, "excluded_candidates": [], "candidates": [], "excluded_summary": [], "excluded_count": 0}
    eligible_rows = [r for r in rows if r.get("eligibility") != "excluded"]
    excluded_rows = [r for r in rows if r.get("eligibility") == "excluded"]
    selectable = present_candidates(eligible_rows, site_rows, available_contexts=available_contexts, _site_profiles=_site_profiles) if eligible_rows else []
    excluded, overridable = {}, []
    if excluded_rows:
        avail = available_contexts if available_contexts is not None else raw_candidates.available([str(r["id"]) for r in excluded_rows])
        for options in cluster_releases(excluded_rows):
            primary = max(options, key=lambda o: to_int(o.get("seeders") or 0)) if len(options) > 1 else options[0]
            reason = str(primary.get("exclusion_reason") or "其他原因")
            excluded[reason] = excluded.get(reason, 0) + 1
            if exclusion_overridable(primary.get("exclusion_reason")):
                raw_meta, raw_detail = primary.get("metadata_json"), primary.get("detail_url")
                decoded_meta = _decode_meta_json(raw_meta) if raw_meta else {}
                overridable.append({
                    "id": primary.get("id"), "title": primary.get("title"), "site_name": primary.get("site_name"),
                    "detail_url": safe_detail_url(raw_detail) if raw_detail else None,
                    "publish_date": publish_date(decoded_meta.get("publish_time")) if "publish_time" in decoded_meta else None,
                    "size": primary.get("size"), "seeders": primary.get("seeders"), "resolution": primary.get("resolution"),
                    "codec": primary.get("codec"), "group_name": primary.get("group_name"), "hit_and_run": is_hit_and_run_meta(decoded_meta),
                    "exclusion_reason": primary.get("exclusion_reason"), "context_available": str(primary.get("id")) in avail,
                })
    order = res_order if res_order is not None else set(resolution_order())
    preferred = [c for c in selectable if c.get("resolution") in order]
    visible = [c for c in selectable if not preferred or c.get("resolution") in order or c.get("in_selection")]
    if len(fallbacks := [c for c in visible if c.get("recommendation") == "fallback"]) > 1:
        best = max((c for c in fallbacks if not c.get("in_selection")), key=lambda i: to_int(i.get("seeders") or 0), default=None)
        keep = {id(c) for c in fallbacks if c.get("in_selection")} or ({id(best)} if best is not None else set())
        visible = [c for c in visible if c.get("recommendation") != "fallback" or id(c) in keep]
    overridable.sort(key=lambda i: -to_int(i.get("seeders") or 0))
    expire_at = None
    if pending := [c for c in selectable if not c.get("in_selection") and c.get("created_at")]:
        try:
            expire_at = (max(datetime.fromisoformat(str(c["created_at"])) for c in pending) + timedelta(days=CANDIDATE_RETENTION_DAYS)).isoformat()
        except ValueError:
            expire_at = None
    return {
        "candidates_expire_at": expire_at, "excluded_candidates": overridable[:6], "candidates": visible,
        "excluded_summary": [{"reason": r, "count": c} for r, c in sorted(excluded.items(), key=lambda p: -p[1])],
        "excluded_count": sum(excluded.values()),
    }
