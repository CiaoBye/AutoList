import json
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator
from . import migrations
from .candidate_policy import DEFAULT_POLICY
from .config import settings
from .migrations import SCHEMA_VERSION
_TABLES = (
    "playlists(id INTEGER PRIMARY KEY AUTOINCREMENT,name TEXT NOT NULL,position INTEGER NOT NULL DEFAULT 0,source_type TEXT,source_url TEXT,source_name TEXT,last_synced_at TEXT,created_at TEXT NOT NULL)",
    "playlist_items(id INTEGER PRIMARY KEY AUTOINCREMENT,playlist_id INTEGER NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,rank_no INTEGER,imdb_id TEXT,original_title TEXT NOT NULL,year INTEGER,chinese_title TEXT,tmdb_id INTEGER,tmdb_title TEXT,tmdb_original_title TEXT,tmdb_year INTEGER,tmdb_imdb_id TEXT,tmdb_checked_at TEXT,tmdb_poster_path TEXT,fanart_poster_url TEXT,tmdb_original_language TEXT,source_tmdb_id INTEGER,source_ref TEXT,fanart_backdrop_url TEXT,tmdb_backdrop_path TEXT,tmdb_overview TEXT,tmdb_alt_titles_json TEXT,emby_item_id TEXT,emby_image_tag TEXT,library_state TEXT NOT NULL DEFAULT 'unknown',library_checked_at TEXT,wait_streak INTEGER NOT NULL DEFAULT 0,next_search_at TEXT,wait_task_id INTEGER,failure_dismissed_id INTEGER,candidates_cleared_at TEXT,identity_check TEXT,tmdb_title_zh_checked_at TEXT,UNIQUE(playlist_id,rank_no))",
    "tmdb_collections(id INTEGER PRIMARY KEY,name TEXT NOT NULL,parts_json TEXT NOT NULL,fetched_at TEXT NOT NULL)",
    "completion_ignored(tmdb_id INTEGER PRIMARY KEY,ignored_at TEXT NOT NULL)",
    "library_scan_tasks(id INTEGER PRIMARY KEY AUTOINCREMENT,playlist_id INTEGER NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,status TEXT NOT NULL,total INTEGER NOT NULL,completed INTEGER NOT NULL DEFAULT 0,in_library INTEGER NOT NULL DEFAULT 0,strm INTEGER NOT NULL DEFAULT 0,error_message TEXT,created_at TEXT NOT NULL,updated_at TEXT NOT NULL)",
    "search_tasks(id INTEGER PRIMARY KEY AUTOINCREMENT,playlist_id INTEGER NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,range_start INTEGER NOT NULL,range_end INTEGER NOT NULL,status TEXT NOT NULL,total INTEGER NOT NULL,completed INTEGER NOT NULL DEFAULT 0,matched INTEGER NOT NULL DEFAULT 0,error_message TEXT,parent_task_id INTEGER,trigger TEXT NOT NULL DEFAULT 'manual',site_ids_json TEXT,item_ids_json TEXT,pair_scope_json TEXT,done_item_ids_json TEXT,created_at TEXT NOT NULL,updated_at TEXT NOT NULL)",
    "search_task_logs(id INTEGER PRIMARY KEY AUTOINCREMENT,task_id INTEGER NOT NULL REFERENCES search_tasks(id) ON DELETE CASCADE,level TEXT NOT NULL,stage TEXT NOT NULL,message TEXT NOT NULL,created_at TEXT NOT NULL)",
    "search_attempts(id INTEGER PRIMARY KEY AUTOINCREMENT,task_id INTEGER NOT NULL REFERENCES search_tasks(id) ON DELETE CASCADE,playlist_item_id INTEGER NOT NULL REFERENCES playlist_items(id) ON DELETE CASCADE,site_id INTEGER REFERENCES pt_sites(id) ON DELETE SET NULL,site_name TEXT NOT NULL,attempt_no INTEGER NOT NULL DEFAULT 1,status TEXT NOT NULL,result_count INTEGER NOT NULL DEFAULT 0,duration_ms INTEGER NOT NULL DEFAULT 0,query_count INTEGER NOT NULL DEFAULT 1,error_code TEXT,error_message TEXT,created_at TEXT NOT NULL,finished_at TEXT NOT NULL)",
    "recognition_tasks(id INTEGER PRIMARY KEY AUTOINCREMENT,playlist_id INTEGER NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,status TEXT NOT NULL,total INTEGER NOT NULL,completed INTEGER NOT NULL DEFAULT 0,matched INTEGER NOT NULL DEFAULT 0,error_message TEXT,created_at TEXT NOT NULL,updated_at TEXT NOT NULL,mode TEXT NOT NULL DEFAULT 'missing',corrected INTEGER NOT NULL DEFAULT 0)",
    "candidates(id TEXT PRIMARY KEY,task_id INTEGER NOT NULL REFERENCES search_tasks(id) ON DELETE CASCADE,playlist_item_id INTEGER NOT NULL REFERENCES playlist_items(id) ON DELETE CASCADE,candidate_index INTEGER NOT NULL,title TEXT NOT NULL,site_name TEXT,size INTEGER,seeders INTEGER,resolution TEXT,codec TEXT,group_name TEXT,group_tier INTEGER NOT NULL DEFAULT 9,score INTEGER NOT NULL DEFAULT 0,score_breakdown TEXT,ranking INTEGER NOT NULL,recommendation TEXT NOT NULL DEFAULT 'manual',recommendation_reason TEXT,resource_key TEXT,library_state TEXT NOT NULL DEFAULT 'unknown',is_manual_only INTEGER NOT NULL DEFAULT 0,eligibility TEXT NOT NULL DEFAULT 'eligible',exclusion_reason TEXT,profile_id TEXT,metadata_json TEXT NOT NULL,created_at TEXT NOT NULL)",
    "candidate_contexts(candidate_id TEXT PRIMARY KEY,payload BLOB NOT NULL,key_id TEXT NOT NULL,created_at TEXT NOT NULL,expires_at TEXT NOT NULL)",
    "torrent_media(hash TEXT PRIMARY KEY,title TEXT,year INTEGER,tmdb_id INTEGER,poster_path TEXT,source TEXT NOT NULL,checked_at TEXT NOT NULL,media_type TEXT)",
    "sync_events(id INTEGER PRIMARY KEY AUTOINCREMENT,source TEXT NOT NULL,kind TEXT NOT NULL,hash TEXT,tmdb_id INTEGER,fields_json TEXT,received_at TEXT NOT NULL)",
    "selection_items(candidate_id TEXT PRIMARY KEY REFERENCES candidates(id) ON DELETE CASCADE,selected_at TEXT NOT NULL)",
    "download_history(id INTEGER PRIMARY KEY AUTOINCREMENT,candidate_id TEXT,playlist_item_id INTEGER,playlist_item_snapshot_json TEXT,resource_key TEXT,title TEXT NOT NULL,torrent_name TEXT NOT NULL,site_name TEXT,submission_hash TEXT,hit_and_run INTEGER NOT NULL DEFAULT 0,success INTEGER NOT NULL,message TEXT,created_at TEXT NOT NULL)",
    "automation_runs(id INTEGER PRIMARY KEY AUTOINCREMENT,playlist_id INTEGER NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,trigger TEXT NOT NULL DEFAULT 'manual',status TEXT NOT NULL,stage TEXT NOT NULL DEFAULT 'queued',total INTEGER NOT NULL DEFAULT 0,completed INTEGER NOT NULL DEFAULT 0,recognized INTEGER NOT NULL DEFAULT 0,searched INTEGER NOT NULL DEFAULT 0,recommended INTEGER NOT NULL DEFAULT 0,message TEXT,created_at TEXT NOT NULL,updated_at TEXT NOT NULL)",
    "notifications(id INTEGER PRIMARY KEY AUTOINCREMENT,level TEXT NOT NULL DEFAULT 'info',title TEXT NOT NULL,message TEXT NOT NULL,read INTEGER NOT NULL DEFAULT 0,created_at TEXT NOT NULL)",
    "app_config(key TEXT PRIMARY KEY,value TEXT NOT NULL)",
    "pt_sites(id INTEGER PRIMARY KEY AUTOINCREMENT,name TEXT NOT NULL UNIQUE,adapter TEXT NOT NULL,base_url TEXT NOT NULL DEFAULT '',api_key TEXT NOT NULL DEFAULT '',cookie TEXT NOT NULL DEFAULT '',user_agent TEXT NOT NULL DEFAULT '',priority INTEGER NOT NULL DEFAULT 100,timeout_seconds INTEGER NOT NULL DEFAULT 30,rss_url TEXT NOT NULL DEFAULT '',icon_url TEXT NOT NULL DEFAULT '',proxy INTEGER NOT NULL DEFAULT 0,limit_interval INTEGER,limit_count INTEGER,limit_gap INTEGER,search_enabled INTEGER NOT NULL DEFAULT 1,supplement_only INTEGER NOT NULL DEFAULT 0,hit_and_run INTEGER NOT NULL DEFAULT 0,migration_note TEXT,last_status TEXT NOT NULL DEFAULT 'untested',last_message TEXT,last_duration_ms INTEGER,last_tested_at TEXT,account_uploaded INTEGER,account_downloaded INTEGER,account_ratio REAL,account_bonus REAL,account_seeding INTEGER,account_stats_checked_at TEXT,account_stats_error TEXT,enabled INTEGER NOT NULL DEFAULT 1,created_at TEXT NOT NULL)",
)
SCHEMA = "PRAGMA foreign_keys = ON;\n" + "\n".join(f"CREATE TABLE IF NOT EXISTS {t};" for t in _TABLES)
_IDX_SPECS = (
    ("idx_sync_events_received", "sync_events(received_at)"), ("idx_search_attempts_task", "search_attempts(task_id)"),
    ("idx_download_history_candidate", "download_history(candidate_id)"), ("idx_download_history_item", "download_history(playlist_item_id)"),
    ("idx_download_history_resource_key", "download_history(resource_key)"), ("idx_search_attempts_site", "search_attempts(site_id)"),
    ("idx_search_task_logs_task", "search_task_logs(task_id)"), ("idx_candidates_task", "candidates(task_id)"),
    ("idx_candidates_item", "candidates(playlist_item_id)"), ("idx_candidates_item_task", "candidates(playlist_item_id,task_id)"),
    ("idx_candidates_item_task_elig", "candidates(playlist_item_id,task_id,eligibility)"),
    ("idx_search_attempts_item_finished", "search_attempts(playlist_item_id,finished_at)"),
    ("idx_search_attempts_item_task", "search_attempts(playlist_item_id,task_id)"), ("idx_search_tasks_status_updated", "search_tasks(status,updated_at)"),
    ("idx_search_tasks_updated_dt", "search_tasks(datetime(updated_at))"), ("idx_search_tasks_playlist", "search_tasks(playlist_id)"),
    ("idx_library_scan_tasks_playlist", "library_scan_tasks(playlist_id)"), ("idx_recognition_tasks_playlist", "recognition_tasks(playlist_id)"),
    ("idx_automation_runs_playlist", "automation_runs(playlist_id)"), ("idx_notifications_read_created", "notifications(read,created_at)"),
    ("idx_playlist_items_playlist_rank", "playlist_items(playlist_id,rank_no)"), ("idx_candidates_created_dt", "candidates(datetime(created_at))"),
    ("idx_search_attempts_finished_dt", "search_attempts(datetime(finished_at))"), ("idx_search_task_logs_created_dt", "search_task_logs(datetime(created_at))"),
    ("idx_notifications_created_dt", "notifications(datetime(created_at))"),
)
_UNIQUE_ACTIVE = ("automation_runs", "recognition_tasks", "library_scan_tasks")
INDEXES = "\n".join(
    [f"CREATE INDEX IF NOT EXISTS {n} ON {d};" for n, d in _IDX_SPECS]
    + [f"CREATE UNIQUE INDEX IF NOT EXISTS idx_{t.split('_')[0]}_active_playlist ON {t}(playlist_id) WHERE status IN ('queued','running');" for t in _UNIQUE_ACTIVE]
).replace("idx_library_active_playlist", "idx_library_scan_active_playlist")
_local = threading.local()
_pool_gen, _write_gen = 0, 0
def db_write_generation() -> int:
    return _write_gen
def db_read_version(conn: sqlite3.Connection) -> tuple[str, int, int, int]:
    return (settings.data_dir, _pool_gen, _write_gen, int(conn.execute("PRAGMA data_version").fetchone()[0]))
def close_connections() -> None:
    global _pool_gen, _write_gen
    _pool_gen, _write_gen = _pool_gen + 1, _write_gen + 1
    if (conn := getattr(_local, "conn", None)) is not None:
        try:
            conn.close()
        except sqlite3.Error:
            pass
        _local.conn, _local.data_dir, _local.gen, _local.depth = None, None, -1, 0
def initialize() -> None:
    close_connections()
    Path(settings.data_dir).mkdir(parents=True, exist_ok=True)
    with connect() as conn:
        if (prev := int(conn.execute("PRAGMA user_version").fetchone()[0])) > SCHEMA_VERSION:
            raise RuntimeError(f"数据库版本 {prev} 高于当前程序支持的版本 {SCHEMA_VERSION}，已停止启动以避免降级覆盖")
        conn.execute("PRAGMA journal_mode = WAL")
        for m in migrations.pending(prev, before_schema=True):
            m.apply(conn)
        conn.executescript(SCHEMA)
        migrations.add_missing_columns(conn)
        for m in migrations.pending(prev, before_schema=False):
            m.apply(conn)
        conn.executescript(INDEXES)
        for k, v in (("candidate_limit", "6"), ("candidate_policy", json_value(DEFAULT_POLICY))):
            conn.execute("INSERT OR IGNORE INTO app_config(key, value) VALUES (?, ?)", (k, v))
        conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
    (Path(settings.data_dir) / "playlist-autodown.db").chmod(0o600)
def _thread_conn() -> sqlite3.Connection:
    data_dir, conn = settings.data_dir, getattr(_local, "conn", None)
    if conn is not None and _local.data_dir == data_dir and _local.gen == _pool_gen:
        return conn
    if conn is not None:
        try:
            conn.close()
        except sqlite3.Error:
            pass
    conn = sqlite3.connect(f"{data_dir}/playlist-autodown.db", timeout=5.0)
    conn.row_factory = sqlite3.Row
    for pragma in ("foreign_keys = ON", "busy_timeout = 5000", "synchronous = NORMAL", "cache_size = -16000", "temp_store = MEMORY"):
        conn.execute(f"PRAGMA {pragma}")
    _local.conn, _local.data_dir, _local.gen, _local.depth = conn, data_dir, _pool_gen, 0
    return conn
@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    global _write_gen
    conn, depth = _thread_conn(), _local.depth
    _local.depth = depth + 1
    try:
        yield conn
        if depth == 0 and conn.in_transaction:
            conn.commit()
            _write_gen += 1
    except BaseException:
        if depth == 0 and conn.in_transaction:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
        raise
    finally:
        _local.depth = depth
def config_values() -> dict[str, str]:
    with connect() as conn:
        return {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM app_config")}
def save_config(values: dict[str, str]) -> None:
    with connect() as conn:
        for k, v in values.items():
            if k in {"candidate_limit", "candidate_policy"}:
                conn.execute("INSERT INTO app_config(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k, v))
def cleanup_old_data() -> int:
    stmts = (
        "UPDATE search_tasks SET status='archived' WHERE status IN ('failed','partial','interrupted','cancelled') AND datetime(updated_at) < datetime('now', '-24 hours')",
        "UPDATE search_tasks SET status='archived' WHERE status='completed' AND datetime(updated_at) < datetime('now', '-30 days')",
        "DELETE FROM candidates WHERE datetime(created_at) < datetime('now', '-30 days')",
        "DELETE FROM search_attempts WHERE datetime(finished_at) < datetime('now', '-30 days')",
        "DELETE FROM search_task_logs WHERE datetime(created_at) < datetime('now', '-14 days')",
        "DELETE FROM notifications WHERE datetime(created_at) < datetime('now', '-30 days')",
        "DELETE FROM sync_events WHERE datetime(received_at) < datetime('now', '-30 days')",
    )
    with connect() as conn:
        return sum(conn.execute(s).rowcount for s in stmts)
def json_value(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
