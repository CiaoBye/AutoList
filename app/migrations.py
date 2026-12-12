"""数据库迁移：按编号排列的步骤，以及启动时幂等补齐的新增列。"""
from __future__ import annotations
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urlparse, urlunparse
from .security import sanitize_sensitive_text
from .util import resource_fingerprint
def _cols(spec: str) -> dict[str, str]:
    return {p[0]: p[1] for item in spec.split(",") if (p := item.strip().split(" ", 1))}
ADDED_COLUMNS: dict[str, dict[str, str]] = {
    "candidates": _cols("codec TEXT,score INTEGER NOT NULL DEFAULT 0,score_breakdown TEXT,recommendation TEXT NOT NULL DEFAULT 'manual',recommendation_reason TEXT,resource_key TEXT,eligibility TEXT NOT NULL DEFAULT 'eligible',exclusion_reason TEXT,profile_id TEXT,detail_url TEXT,submitted_at TEXT"),
    "playlists": _cols("position INTEGER NOT NULL DEFAULT 0,source_type TEXT,source_url TEXT,source_name TEXT,last_synced_at TEXT,automation_enabled INTEGER NOT NULL DEFAULT 0,automation_auto_select INTEGER NOT NULL DEFAULT 0,automation_batch_size INTEGER NOT NULL DEFAULT 50,sync_enabled INTEGER NOT NULL DEFAULT 0,sync_interval_hours INTEGER NOT NULL DEFAULT 24,next_sync_at TEXT,last_sync_status TEXT,last_sync_message TEXT"),
    "playlist_items": _cols("watched INTEGER,library_tier INTEGER,library_size INTEGER,library_copies INTEGER,collection_id INTEGER,wait_streak INTEGER NOT NULL DEFAULT 0,next_search_at TEXT,wait_task_id INTEGER,failure_dismissed_id INTEGER,candidates_cleared_at TEXT,identity_check TEXT,tmdb_title_zh_checked_at TEXT,library_state TEXT NOT NULL DEFAULT 'unknown',library_checked_at TEXT,emby_item_id TEXT,emby_image_tag TEXT,tmdb_title TEXT,tmdb_original_title TEXT,tmdb_year INTEGER,tmdb_imdb_id TEXT,tmdb_checked_at TEXT,tmdb_poster_path TEXT,fanart_poster_url TEXT,tmdb_original_language TEXT,source_tmdb_id INTEGER,source_ref TEXT,fanart_backdrop_url TEXT,tmdb_backdrop_path TEXT,tmdb_overview TEXT,tmdb_alt_titles_json TEXT"),
    "pt_sites": _cols("auto_paused_at TEXT,auto_paused_reason TEXT,user_agent TEXT NOT NULL DEFAULT '',priority INTEGER NOT NULL DEFAULT 100,timeout_seconds INTEGER NOT NULL DEFAULT 30,rss_url TEXT NOT NULL DEFAULT '',icon_url TEXT NOT NULL DEFAULT '',proxy INTEGER NOT NULL DEFAULT 0,limit_interval INTEGER,limit_count INTEGER,limit_gap INTEGER,last_status TEXT NOT NULL DEFAULT 'untested',last_message TEXT,last_tested_at TEXT,last_duration_ms INTEGER,search_enabled INTEGER NOT NULL DEFAULT 1,migration_note TEXT,supplement_only INTEGER NOT NULL DEFAULT 0,hit_and_run INTEGER NOT NULL DEFAULT 0,account_uploaded INTEGER,account_downloaded INTEGER,account_ratio REAL,account_bonus REAL,account_seeding INTEGER,account_stats_checked_at TEXT,account_stats_error TEXT,cookie_updated_at TEXT,cookie_source TEXT"),
    "search_tasks": _cols("parent_task_id INTEGER,trigger TEXT NOT NULL DEFAULT 'manual',site_ids_json TEXT,item_ids_json TEXT,pair_scope_json TEXT,done_item_ids_json TEXT,upgrade_above INTEGER"),
    "search_attempts": _cols("query_count INTEGER NOT NULL DEFAULT 1"),
    "download_history": _cols("playlist_item_id INTEGER,submission_hash TEXT,playlist_item_snapshot_json TEXT,resource_key TEXT,hit_and_run INTEGER NOT NULL DEFAULT 0"),
    "torrent_media": _cols("media_type TEXT"),
    "recognition_tasks": _cols("mode TEXT NOT NULL DEFAULT 'missing',corrected INTEGER NOT NULL DEFAULT 0"),
}
def add_missing_columns(conn: sqlite3.Connection) -> None:
    for table, columns in ADDED_COLUMNS.items():
        existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        for col, defn in columns.items():
            if col not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {defn}")
@dataclass(frozen=True)
class Migration:
    version: int
    description: str
    apply: Callable[[sqlite3.Connection], None]
    before_schema: bool = False
def _exec_all(*stmts: str) -> Callable[[sqlite3.Connection], None]:
    def _run(conn: sqlite3.Connection) -> None:
        for s in stmts:
            conn.execute(s)
    return _run
def _rename_selection_storage(conn: sqlite3.Connection) -> None:
    tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    if "cart_items" in tables and "selection_items" not in tables:
        conn.execute("ALTER TABLE cart_items RENAME TO selection_items")
    if "playlists" in tables:
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(playlists)").fetchall()}
        if "automation_auto_cart" in cols and "automation_auto_select" not in cols:
            conn.execute("ALTER TABLE playlists RENAME COLUMN automation_auto_cart TO automation_auto_select")
def _retire_duplicate_active_tasks(conn: sqlite3.Connection) -> None:
    for table, col, msg in (("automation_runs", "message", "重复的自动化任务已被中断"), ("recognition_tasks", "error_message", "重复的识别任务已被中断"), ("library_scan_tasks", "error_message", "重复的入库检查任务已被中断")):
        conn.execute(
            f"UPDATE {table} SET status='interrupted', {col}=COALESCE(NULLIF({col},''),?), updated_at=datetime('now') "
            f"WHERE status IN ('queued','running') AND EXISTS (SELECT 1 FROM {table} AS newer WHERE newer.playlist_id={table}.playlist_id AND newer.status IN ('queued','running') AND newer.id>{table}.id)",
            (msg,),
        )
def _backfill_download_history(conn: sqlite3.Connection) -> None:
    conn.execute("UPDATE download_history SET playlist_item_id=(SELECT playlist_item_id FROM candidates WHERE candidates.id=download_history.candidate_id) WHERE playlist_item_id IS NULL AND candidate_id IS NOT NULL")
    for row in conn.execute("SELECT h.rowid AS _rowid_,h.title,h.torrent_name,c.resource_key AS candidate_resource_key,c.title AS candidate_title,c.size AS candidate_size FROM download_history h LEFT JOIN candidates c ON c.id=h.candidate_id WHERE h.resource_key IS NULL OR h.resource_key=''").fetchall():
        if rk := row["candidate_resource_key"] or resource_fingerprint(row["candidate_title"] or row["torrent_name"] or row["title"] or "", row["candidate_size"]):
            conn.execute("UPDATE download_history SET resource_key=? WHERE rowid=?", (rk, row["_rowid_"]))
def _sanitize_stored_messages(conn: sqlite3.Connection) -> None:
    for table, col, limit in (("download_history", "message", 1000), ("search_tasks", "error_message", 500), ("search_task_logs", "message", 1000), ("recognition_tasks", "error_message", 500), ("library_scan_tasks", "error_message", 500), ("pt_sites", "last_message", 500), ("search_attempts", "error_message", 500), ("notifications", "message", 1000)):
        for row in conn.execute(f"SELECT rowid AS _rowid_,{col} AS value FROM {table} WHERE {col} IS NOT NULL AND {col}!=''").fetchall():
            if (cleaned := sanitize_sensitive_text(row["value"], limit)) != row["value"]:
                conn.execute(f"UPDATE {table} SET {col}=? WHERE rowid=?", (cleaned, row["_rowid_"]))
_LEGACY_SITE_DOMAINS: tuple[tuple[str, str], ...] = (("hddolby.com", "www.uhddolby.com"), ("chdbits.co", "ptchdbits.co"))
def _rewrite_legacy_site_url(value: str | None) -> str:
    raw = str(value or "")
    if not (stripped := raw.strip()):
        return raw
    parsed = urlparse(stripped)
    host = (parsed.hostname or "").lower()
    if not host:
        return raw
    for old_domain, new_host in _LEGACY_SITE_DOMAINS:
        if host == old_domain or host.endswith(f".{old_domain}"):
            netloc = f"{new_host}:{parsed.port}" if parsed.port else new_host
            return urlunparse((parsed.scheme or "https", netloc, parsed.path, parsed.params, parsed.query, parsed.fragment))
    return raw
def _migrate_legacy_site_domains(conn: sqlite3.Connection) -> None:
    for row in conn.execute("SELECT id, base_url, rss_url, icon_url FROM pt_sites").fetchall():
        base_url, rss_url, icon_url = _rewrite_legacy_site_url(row["base_url"]), _rewrite_legacy_site_url(row["rss_url"]), _rewrite_legacy_site_url(row["icon_url"])
        if (base_url, rss_url, icon_url) != (str(row["base_url"] or ""), str(row["rss_url"] or ""), str(row["icon_url"] or "")):
            conn.execute("UPDATE pt_sites SET base_url=?, rss_url=?, icon_url=? WHERE id=?", (base_url, rss_url, icon_url, row["id"]))
MIGRATIONS: tuple[Migration, ...] = (
    Migration(4, "按 Cookie 与 RSS 重算站点适配器，清空旧的英文账户错误", _exec_all(
        "UPDATE pt_sites SET adapter=CASE WHEN lower(base_url) LIKE '%m-team%' OR lower(base_url) LIKE '%mteam%' THEN 'mteam' WHEN lower(base_url) LIKE '%torznab%' OR lower(base_url) LIKE '%api?t=%' OR lower(base_url) LIKE '%t=caps%' THEN 'torznab' WHEN trim(COALESCE(cookie,''))='' AND trim(COALESCE(rss_url,''))!='' THEN 'rss' ELSE 'nexusphp' END WHERE adapter IN ('rss','nexusphp')",
        "UPDATE pt_sites SET account_stats_error=NULL, account_stats_checked_at=NULL WHERE account_stats_error IS NOT NULL",
    )),
    Migration(7, "海报改为按原语言挑选，重新挑选 fanart 海报", _exec_all("UPDATE playlist_items SET fanart_poster_url=NULL")),
    Migration(13, "“下载车”改名为待入馆清单（selection）", _rename_selection_storage, before_schema=True),
    Migration(14, "中断同一片单重复的进行中任务", _retire_duplicate_active_tasks),
    Migration(15, "提交记录回填影片编号与资源指纹", _backfill_download_history),
    Migration(16, "停用自动加入清单与经 MoviePilot 搜索的旧设置", _exec_all(
        "UPDATE playlists SET automation_auto_select=0 WHERE automation_auto_select!=0",
        "UPDATE pt_sites SET adapter=CASE WHEN lower(base_url) LIKE '%m-team%' THEN 'mteam' ELSE 'nexusphp' END, enabled=1, search_enabled=0, migration_note='旧站点映射已迁移，请补充独立认证后再参与搜索' WHERE adapter IN ('moviepilot','moviepilot_site')",
    )),
    Migration(17, "为旧的失败寻片任务补一条日志", _exec_all("INSERT INTO search_task_logs(task_id,level,stage,message,created_at) SELECT id,'error','legacy',COALESCE(NULLIF(error_message,''),'旧任务异常停止，历史版本未记录详细阶段'),updated_at FROM search_tasks t WHERE status='failed' AND NOT EXISTS(SELECT 1 FROM search_task_logs l WHERE l.task_id=t.id)")),
    Migration(18, "清理外键未生效时遗留的孤立行", _exec_all(
        "DELETE FROM search_task_logs WHERE task_id NOT IN (SELECT id FROM search_tasks)",
        "DELETE FROM search_attempts WHERE task_id NOT IN (SELECT id FROM search_tasks)",
        "DELETE FROM recognition_tasks WHERE playlist_id NOT IN (SELECT id FROM playlists)",
        "DELETE FROM library_scan_tasks WHERE playlist_id NOT IN (SELECT id FROM playlists)",
        "DELETE FROM playlist_items WHERE playlist_id NOT IN (SELECT id FROM playlists)",
    )),
    Migration(19, "脱敏历史错误文本", _sanitize_stored_messages),
    Migration(20, "重新识别没有 TMDB 编号的 MoviePilot 下载历史缓存", _exec_all("DELETE FROM torrent_media WHERE source='moviepilot' AND tmdb_id IS NULL")),
    Migration(21, "种子识别缓存带上电影 / 剧集类型，清空旧缓存重新识别", _exec_all("DELETE FROM torrent_media")),
    Migration(22, "为全站 H&R 站点预设默认值", _exec_all("UPDATE pt_sites SET hit_and_run=1 WHERE lower(base_url) LIKE '%totheglory.im%'")),
    Migration(23, "迁移高清杜比与彩虹岛旧域名至新域名", _migrate_legacy_site_domains),
)
SCHEMA_VERSION = max(m.version for m in MIGRATIONS)
def pending(previous_version: int, *, before_schema: bool) -> list[Migration]:
    return [m for m in sorted(MIGRATIONS, key=lambda x: x.version) if m.version > previous_version and m.before_schema == before_schema]
