"""Candidate presentation for the film detail and pick views.

候选按“同一影片 + 同一资源”折叠为一行，跨站点的同种发布保留在 ``site_options``。
下载上下文（``raw_candidates``）加密存库、7 天有效，``context_available`` 告诉界面
该候选能否直接加入待入馆清单。
"""

from __future__ import annotations

import json
import re
from email.utils import parsedate_to_datetime
from functools import lru_cache
from typing import Any

from ..candidate_policy import exclusion_overridable, normalized_policy
from ..database import config_values, db_read_version
from ..state import raw_candidates
from ..domain.releases import cluster_releases
from ..util import promotion_expired, resource_fingerprint, to_int, volume_factor_value
from ..outbound import safe_detail_url
from .films import CANDIDATE_RETENTION_DAYS, current_candidate_tasks

_PUBLISH_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")


@lru_cache(maxsize=1024)
def _decode_meta_json(raw: str) -> dict[str, Any]:
    try:
        val = json.loads(raw)
        return val if isinstance(val, dict) else {}
    except (TypeError, json.JSONDecodeError):
        return {}


@lru_cache(maxsize=256)
def _decode_breakdown_json(raw: str) -> list[Any]:
    try:
        val = json.loads(raw)
        return val if isinstance(val, list) else []
    except (TypeError, json.JSONDecodeError):
        return []


@lru_cache(maxsize=512)
def _publish_date_str(text: str) -> str | None:
    match = _PUBLISH_DATE_RE.match(text)
    if match:
        return match.group(1)
    try:
        return parsedate_to_datetime(text).date().isoformat()
    except (TypeError, ValueError, IndexError):
        return None


def publish_date(value: Any) -> str | None:
    """站点给出的发布时间统一成日期（YYYY-MM-DD）；RSS 的 RFC 822 时间也换算，认不出时不显示。"""
    if not value:
        return None
    text = value.strip() if type(value) is str else str(value).strip()
    return _publish_date_str(text) if text else None


def present_candidates(
    rows: list[dict[str, Any]],
    site_rows: list[dict[str, Any]],
    *,
    available_contexts: set[str] | None = None,
    _site_profiles: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Decode stored candidate rows and fold identical releases across sites."""
    if not rows:
        return []
    site_profiles = _site_profiles if _site_profiles is not None else {str(row["name"]).lower(): row for row in site_rows}
    result = [dict(row) for row in rows]
    available = available_contexts if available_contexts is not None else raw_candidates.available([str(item["id"]) for item in result])
    for item in result:
        raw_detail = item.get("detail_url")
        item["detail_url"] = safe_detail_url(raw_detail) if raw_detail else None
        item["context_available"] = str(item["id"]) in available
        raw_meta = item.pop("metadata_json", None)
        meta = _decode_meta_json(raw_meta) if (raw_meta and raw_meta != "{}") else {}
        item["metadata"] = meta
        raw_bd = item.get("score_breakdown")
        if not raw_bd or raw_bd == "[]":
            item["score_breakdown"] = []
        elif type(raw_bd) is str:
            item["score_breakdown"] = _decode_breakdown_json(raw_bd)
        if not item.get("resource_key"):
            item["resource_key"] = resource_fingerprint(item["title"], item.get("size"))
        sname = item.get("site_name")
        profile = site_profiles.get(sname.lower()) if sname else None
        item["site_priority"] = to_int(profile.get("priority") or 100) if profile else 100
        item["site_icon"] = (profile.get("icon_url") or "") if profile else ""
        vf_raw = meta.get("volume_factor")
        factor = float(vf_raw) if (type(vf_raw) is float or type(vf_raw) is int) else volume_factor_value(vf_raw)
        raw_labels = meta.get("labels") or ()
        item["volume_factor"] = factor
        is_free = factor == 0 or (bool(raw_labels) and any(str(label).lower() in ("free", "免费", "freeleech") for label in raw_labels))
        until = meta.get("promotion_until")
        if is_free and until and promotion_expired(until):
            is_free = False
            until = None
        item["is_free"] = is_free
        item["free_until"] = until if is_free else None
    # 按 (playlist_item_id, eligibility) 划分作用域，各作用域内用置换不变的连通分量聚类折叠。
    by_scope: dict[tuple[int, str], list[dict[str, Any]]] = {}
    for item in result:
        scope = (to_int(item["playlist_item_id"]), str(item.get("eligibility") or "eligible"))
        by_scope.setdefault(scope, []).append(item)
    grouped: list[dict[str, Any]] = []
    for scope_items in by_scope.values():
        for options in cluster_releases(scope_items):
            if len(options) > 1:
                top_seeders = max(to_int(o.get("seeders") or 0) for o in options)
                free_floor = 3 if top_seeders < 6 else top_seeders / 2
                options.sort(key=lambda it: (
                    0 if it["is_free"] and to_int(it.get("seeders") or 0) >= free_floor else 1,
                    -to_int(it.get("seeders") or 0), it["site_priority"], 0 if it["is_free"] else 1,
                    it["volume_factor"], to_int(it.get("ranking") or 0),
                ))
            primary = options[0]
            site_options = []
            any_selected = 0
            for option in options:
                opt_pub = publish_date(option["metadata"].get("publish_time"))
                in_sel = option.get("in_selection", 0)
                if in_sel:
                    any_selected = 1
                site_options.append({
                    "id": option["id"], "site_name": option.get("site_name"), "seeders": option.get("seeders"),
                    "size": option.get("size"), "is_free": option["is_free"], "free_until": option["free_until"],
                    "site_priority": option["site_priority"], "volume_factor": option["volume_factor"],
                    "labels": option["metadata"].get("labels", []), "in_selection": in_sel,
                    "context_available": option["context_available"], "detail_url": option["detail_url"],
                    "publish_time": option["metadata"].get("publish_time"), "publish_date": opt_pub,
                    "title": option["title"],
                })
            primary["site_count"] = len(options)
            primary["publish_date"] = site_options[0]["publish_date"]
            primary["site_options"] = site_options
            vf = primary["volume_factor"]
            factor_label = "免费" if vf == 0 else (f"下载 {to_int(vf * 100)}%" if vf < 1 else "普通")
            primary["site_selection_reason"] = (
                f"站点优先级 {primary['site_priority']} · {factor_label} · {to_int(primary.get('seeders') or 0)} 做种"
            )
            primary["in_selection"] = any_selected
            grouped.append(primary)
    grouped.sort(key=lambda item: (to_int(item["rank_no"] or 0), to_int(item.get("ranking") or 0)))
    return grouped


_CANDIDATE_ROWS_CACHE: dict[tuple[Any, ...], dict[int, list[dict[str, Any]]]] = {}


def latest_candidate_rows(conn: Any, item_ids: list[int]) -> dict[int, list[dict[str, Any]]]:
    """Candidates from each film's current candidate tasks (see ``current_candidate_tasks``), batched."""
    if not item_ids:
        return {}
    cache_key = (db_read_version(conn), tuple(sorted(set(item_ids))))
    cached = _CANDIDATE_ROWS_CACHE.get(cache_key)
    if cached is not None:
        return cached
    chains = current_candidate_tasks(conn, item_ids)
    if not chains:
        return {}
    chain_sets = {iid: set(tlist) for iid, tlist in chains.items()}
    all_tids = sorted({tid for tlist in chains.values() for tid in tlist})
    marks = ",".join("?" for _ in chains)
    t_marks = ",".join("?" for _ in all_tids)
    prev_factory = conn.row_factory
    conn.row_factory = None
    try:
        cur = conn.execute(
            f"""SELECT c.*, p.rank_no, p.original_title, p.year, p.chinese_title,
                       p.tmdb_title,p.tmdb_original_title,p.tmdb_year,p.tmdb_imdb_id,
                       CASE WHEN sel.candidate_id IS NULL THEN 0 ELSE 1 END AS in_selection,
                       t.upgrade_above AS upgrade_above
                FROM candidates c
                JOIN playlist_items p ON p.id=c.playlist_item_id
                LEFT JOIN selection_items sel ON sel.candidate_id=c.id
                LEFT JOIN search_tasks t ON t.id=c.task_id
                WHERE c.playlist_item_id IN ({marks}) AND c.task_id IN ({t_marks})
                ORDER BY c.playlist_item_id, c.ranking""",  # nosec B608
            (*chains, *all_tids),
        )
        cols = [d[0] for d in cur.description]
        item_idx = cols.index("playlist_item_id")
        task_idx = cols.index("task_id")
        rows = cur.fetchall()
    finally:
        conn.row_factory = prev_factory
    grouped: dict[int, list[dict[str, Any]]] = {}
    for row in rows:
        item_id = row[item_idx]
        if row[task_idx] in chain_sets[item_id]:
            grouped.setdefault(item_id, []).append(dict(zip(cols, row)))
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
    rows: list[dict[str, Any]],
    site_rows: list[dict[str, Any]],
    *,
    available_contexts: set[str] | None = None,
    res_order: set[str] | None = None,
    _site_profiles: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Split one film's candidates into selectable ones and a summary of exclusion reasons."""
    if not rows:
        return {
            "candidates_expire_at": None,
            "excluded_candidates": [],
            "candidates": [],
            "excluded_summary": [],
            "excluded_count": 0,
        }
    eligible_rows = [r for r in rows if r.get("eligibility") != "excluded"]
    excluded_rows = [r for r in rows if r.get("eligibility") == "excluded"]
    selectable = present_candidates(eligible_rows, site_rows, available_contexts=available_contexts, _site_profiles=_site_profiles) if eligible_rows else []
    excluded: dict[str, int] = {}
    overridable_list: list[dict[str, Any]] = []
    if excluded_rows:
        avail = available_contexts if available_contexts is not None else raw_candidates.available([str(r["id"]) for r in excluded_rows])
        for options in cluster_releases(excluded_rows):
            primary = max(options, key=lambda o: to_int(o.get("seeders") or 0)) if len(options) > 1 else options[0]
            reason = str(primary.get("exclusion_reason") or "其他原因")
            excluded[reason] = excluded.get(reason, 0) + 1
            if exclusion_overridable(primary.get("exclusion_reason")):
                raw_meta = primary.get("metadata_json")
                pub = publish_date(_decode_meta_json(raw_meta).get("publish_time")) if (raw_meta and "publish_time" in raw_meta) else None
                raw_detail = primary.get("detail_url")
                overridable_list.append({
                    "id": primary.get("id"),
                    "title": primary.get("title"),
                    "site_name": primary.get("site_name"),
                    "detail_url": safe_detail_url(raw_detail) if raw_detail else None,
                    "publish_date": pub,
                    "size": primary.get("size"),
                    "seeders": primary.get("seeders"),
                    "resolution": primary.get("resolution"),
                    "codec": primary.get("codec"),
                    "group_name": primary.get("group_name"),
                    "exclusion_reason": primary.get("exclusion_reason"),
                    "context_available": str(primary.get("id")) in avail,
                })
    order = res_order if res_order is not None else set(resolution_order())
    preferred = [candidate for candidate in selectable if candidate.get("resolution") in order]
    visible = [
        candidate for candidate in selectable
        if not preferred or candidate.get("resolution") in order or candidate.get("in_selection")
    ]
    fallbacks = [candidate for candidate in visible if candidate.get("recommendation") == "fallback"]
    if len(fallbacks) > 1:
        best = max((candidate for candidate in fallbacks if not candidate.get("in_selection")), key=lambda item: to_int(item.get("seeders") or 0), default=None)
        keep = {id(candidate) for candidate in fallbacks if candidate.get("in_selection")}
        if not keep and best is not None:
            keep = {id(best)}
        visible = [candidate for candidate in visible if candidate.get("recommendation") != "fallback" or id(candidate) in keep]
    overridable_list.sort(key=lambda item: -to_int(item.get("seeders") or 0))
    expire_at = None
    pending = [candidate for candidate in selectable if not candidate.get("in_selection") and candidate.get("created_at")]
    if pending:
        from datetime import datetime, timedelta

        try:
            newest = max(datetime.fromisoformat(str(candidate["created_at"])) for candidate in pending)
            expire_at = (newest + timedelta(days=CANDIDATE_RETENTION_DAYS)).isoformat()
        except ValueError:
            expire_at = None
    return {
        "candidates_expire_at": expire_at,
        "excluded_candidates": overridable_list[:6],
        "candidates": visible,
        "excluded_summary": [
            {"reason": reason, "count": count} for reason, count in sorted(excluded.items(), key=lambda pair: -pair[1])
        ],
        "excluded_count": sum(excluded.values()),
    }
