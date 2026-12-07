"""接口返回格式（FastAPI response_model → OpenAPI → 前端类型）。"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, create_model

Number = int | float
FilmStatus = Literal["unrecognized", "unchecked", "missing", "searching", "candidates", "selected", "downloading", "in_library"]
FilmIssue = Literal["no_eligible", "submit_failed", "context_expired", "organize_failed", "download_stalled", "upgradable", "upgrade_ready", "duplicate"]
TaskKind = Literal["search", "recognition", "library", "automation"]
CompletionState = Literal["owned", "listed", "missing", "ignored", "unreleased"]
TransferState = Literal["downloading", "queued", "checking", "stalled", "paused", "error"]
DownloadState = Literal["downloading", "checking", "stalled", "error", "queued", "paused", "seeding", "completed"]
TodoKey = Literal[
    "search_missing", "pick", "submit", "unrecognized", "unchecked", "no_eligible", "submit_failed",
    "context_expired", "download_stalled", "organize_failed", "failing_sites", "empty_sites", "paused_sites",
]


class Model(BaseModel):
    model_config = ConfigDict(extra="ignore")


class ExtraModel(BaseModel):
    model_config = ConfigDict(extra="allow")


def _m(name: str, fields: dict[str, Any], base: type[BaseModel] = Model) -> type[BaseModel]:
    spec = {k: (v if isinstance(v, tuple) else (v, ...)) for k, v in fields.items()}
    return create_model(name, __base__=base, **spec)


PlaylistSummary = _m("PlaylistSummary", {"id": int, "name": str, "source_type": str | None, "item_count": int, "watched_count": (int, 0)})
Film = _m("Film", {
    "id": int, "playlist_id": int, "rank_no": int | None, "title": str, "original_title": str, "year": int | None,
    "tmdb_id": int | None, "imdb_id": str | None, "library_state": str | None, "library_tier": (int | None, None),
    "watched": (bool | None, None), "status": FilmStatus, "status_label": str, "issues": list[FilmIssue],
    "issue_labels": list[str], "transfer": Literal["active", "stalled", "paused", "error", "waiting_library", "unknown"] | None,
    "poster_url": str | None,
})
FilmPage = _m("FilmPage", {"items": list[Film], "total": int, "page": int, "page_size": int, "pages": int, "counts": dict[str, int], "playlists": list[PlaylistSummary]})
SiteOption = _m("SiteOption", {
    "id": str, "title": str, "site_name": str | None, "detail_url": str | None, "publish_date": str | None,
    "seeders": int | None, "size": Number | None, "is_free": bool, "free_until": (str | None, None),
    "in_selection": int, "context_available": bool,
})
_CODED = {
    "id": str, "title": str, "site_name": str | None, "detail_url": str | None, "publish_date": str | None,
    "size": Number | None, "seeders": int | None, "resolution": str | None, "codec": str | None, "group_name": str | None,
}
Candidate = _m("Candidate", {
    **_CODED, "recommendation": str, "recommendation_reason": str | None, "eligibility": str, "in_selection": int,
    "context_available": bool, "is_free": bool, "free_until": (str | None, None), "volume_factor": Number,
    "site_count": int, "site_options": list[SiteOption], "site_selection_reason": str,
})
IdentitySuggestion = _m("IdentitySuggestion", {"tmdb_id": int, "title": str, "year": (int | None, None)})
IdentityFlag = _m("IdentityFlag", {"reason": str, "suggested": (IdentitySuggestion | None, None)})
ExcludedCandidate = _m("ExcludedCandidate", {**_CODED, "exclusion_reason": str | None, "context_available": bool})
ExcludedReason = _m("ExcludedReason", {"reason": str, "count": int})
TransferInfo = _m("TransferInfo", {"state": TransferState, "percent": Number, "rate_bps": int, "eta_seconds": int | None, "peers": int, "error": str | None})
FilmHistoryRecord = _m("FilmHistoryRecord", {
    "id": int, "title": str, "torrent_name": str, "site_name": str | None, "success": int, "message": str | None,
    "created_at": str, "lifecycle_status": str, "status_label": str, "status_reason": str, "next_action": str,
    "transfer": (TransferInfo | None, None),
})
HistoryRecord = _m("HistoryRecord", {"status_source": str}, base=FilmHistoryRecord)
FilmCleared = _m("FilmCleared", {"cleared": int})
FilmSearchSummary = _m("FilmSearchSummary", {"task_id": int, "sites": int, "succeeded": int, "failed": int, "results": int, "finished_at": str | None})
LibraryVersion = _m("LibraryVersion", {"name": str, "size": int | None, "resolution": str | None, "tier": (int | None, None)})
_CAND_VIEW = {
    "candidates": list[Candidate], "excluded_summary": list[ExcludedReason], "excluded_count": int,
    "excluded_candidates": (list[ExcludedCandidate], []), "next_search_at": (str | None, None),
    "identity_flag": (IdentityFlag | None, None), "candidates_expire_at": (str | None, None),
}
FilmDetail = _m("FilmDetail", {
    "backdrop_url": str | None, "playlist_name": str, "library_checked_at": str | None, **_CAND_VIEW,
    "library_versions": (list[LibraryVersion], []), "library_tier": (int | None, None),
    "upgrade_above": (int | None, None), "upgrade_searching": (bool, False), "upgrade_enabled": (bool, True),
    "history": list[FilmHistoryRecord], "search": FilmSearchSummary | None, "search_site_count": int,
}, base=Film)
TmdbMatch = _m("TmdbMatch", {"tmdb_id": int, "title": str, "original_title": str, "year": int | None, "overview": str, "current": bool})
LibraryOverview = _m("LibraryOverview", {"in_library": int, "tiers": dict[str, int], "duplicates": int, "upgradable": int, "total_size": int, "sized": int})
FilmsUpgradeSkipped = _m("FilmsUpgradeSkipped", {"id": int, "title": str, "reason": str})
FilmsUpgradeStarted = _m("FilmsUpgradeStarted", {"started": int, "task_ids": list[int], "skipped": list[FilmsUpgradeSkipped]})
FilmSearchStarted = _m("FilmSearchStarted", {"id": int, "status": str, "total": int})
ActiveTask = _m("ActiveTask", {
    "kind": TaskKind, "id": int, "status": str, "total": int, "completed": int,
    "playlist_id": int, "playlist_name": str, "trigger": (str | None, None), "stage": (str | None, None),
})
Todo = _m("Todo", {"key": TodoKey, "count": int, "names": (list[str] | None, None), "emby_configured": (bool | None, None)})
HomeData = _m("HomeData", {
    "playlists": list[PlaylistSummary], "playlist_id": int | None, "counts": dict[str, int],
    "todos": list[Todo], "tasks": list[ActiveTask], "recent": list[Film], "up_next": list[Film],
})
CurrentRelease = _m("CurrentRelease", {
    "kind": Literal["library", "download"], "name": str, "size": (int | None, None), "resolution": (str | None, None),
    "site": (str | None, None), "percent": (Number | None, None), "idle_hours": (int | None, None),
})
PickItem = _m("PickItem", {"bucket": Literal["candidates", "selected", "upgrade", "no_eligible", "stalled"], "current": (list[CurrentRelease], []), **_CAND_VIEW}, base=Film)
PickSearchProgress = _m("PickSearchProgress", {"task_id": int, "completed": int, "total": int})
PickPage = _m("PickPage", {"items": list[PickItem], "counts": dict[str, int], "playlists": list[PlaylistSummary], "searching": (PickSearchProgress | None, None)})
TimelineEvent = _m("TimelineEvent", {
    "id": str, "at": str | None, "kind": Literal["submit", "search", "recognition", "library", "notice", "system"],
    "level": Literal["info", "success", "warning", "error"], "title": str, "detail": str,
    "film_id": int | None, "task_id": (int | None, None), "task_status": (str | None, None),
})
Timeline = _m("Timeline", {"items": list[TimelineEvent]})
SelectionItem = _m("SelectionItem", {
    "id": str, "title": str, "site_name": str | None, "size": Number | None, "resolution": str | None,
    "library_state": str, "downloading": (bool, False), "rank_no": int | None, "original_title": str,
    "chinese_title": str | None, "tmdb_title": str | None, "tmdb_year": int | None, "year": int | None, "context_available": bool,
})
SelectionToggled = _m("SelectionToggled", {"candidate_id": str, "in_selection": bool})
ExpiredItem = _m("ExpiredItem", {"candidate_id": str, "title": str})
SubmissionNote = _m("SubmissionNote", {"reason": str}, base=ExpiredItem)
SubmitStatus = _m("SubmitStatus", {"running": bool})
SubmitResult = _m("SubmitResult", {
    "submitted": int, "needs_research": int, "expired_items": list[ExpiredItem], "skipped": list[SubmissionNote],
    "blocked_unknown": list[SubmissionNote], "removed": list[SubmissionNote], "blocked_site": list[SubmissionNote],
})
DownloadItem = _m("DownloadItem", {
    "hash": str, "name": str, "media_type": Literal["movie", "tv"] | None, "film_id": int | None,
    "film_title": str | None, "film_year": int | None, "poster_url": str | None, "site": str | None,
    "state": DownloadState, "percent": Number, "size": int, "downloaded": int, "rate_down": int, "rate_up": int,
    "eta_seconds": int | None, "seeders": int, "leechers": int, "ratio": Number | None, "added_at": str | None,
    "done_at": str | None, "error": str | None, "tracker_error": (str | None, None),
})
DownloadSummary = _m("DownloadSummary", {"total": int, "counts": dict[str, int], "download_bps": int, "upload_bps": int, "free_bytes": int | None})
DownloadsPage = _m("DownloadsPage", {"configured": bool, "error": str | None, "items": list[DownloadItem], "summary": DownloadSummary | None, "web_url": str | None, "checked_at": str})
SyncSource = _m("SyncSource", {"configured": bool, "ok": bool, "checked_at": str, "message": str | None})
SyncResult = _m("SyncResult", {"ran_at": str, "duration_ms": int, "sources": dict[str, SyncSource], "downloading": int, "arrived": int, "removed": int})
SyncEventStat = _m("SyncEventStat", {"count": int, "last_at": str | None, "last_kind": str | None})
SyncEventRecord = _m("SyncEventRecord", {"at": str, "source": str, "kind": str, "hash": str | None, "tmdb_id": int | None, "fields": list[str] | None})
SyncStatus = _m("SyncStatus", {"running": bool, "last": SyncResult | None, "interval_seconds": int, "events": dict[str, SyncEventStat], "recent": list[SyncEventRecord]})
TransmissionHooks = _m("TransmissionHooks", {"added": str, "done": str})
SyncWebhooks = _m("SyncWebhooks", {"paths": dict[str, str], "transmission_hooks": TransmissionHooks | None})
SyncEventAccepted = _m("SyncEventAccepted", {"accepted": bool})
HistoryCleared = _m("HistoryCleared", {"deleted": int, "status": str})
AttemptSummary = _m("AttemptSummary", {"total": int, "succeeded": int | None, "failed": int | None})
SearchTask = _m("SearchTask", {
    "id": int, "playlist_id": int, "range_start": int, "range_end": int, "status": str, "total": int,
    "completed": int, "matched": int, "trigger": str, "parent_task_id": int | None, "error_message": str | None,
    "created_at": str, "updated_at": str, "attempt_summary": AttemptSummary,
})
SearchAttempt = _m("SearchAttempt", {
    "id": int, "playlist_item_id": int, "rank_no": int | None, "original_title": str, "site_id": int | None,
    "site_name": str, "attempt_no": int, "status": str, "result_count": int, "duration_ms": int,
    "error_code": str | None, "error_message": str | None, "finished_at": str,
})
SiteAttemptSummary = _m("SiteAttemptSummary", {"site_id": int | None, "site_name": str, "average_ms": int | None, "verify_url": (str | None, None)}, base=AttemptSummary)
SearchAttempts = _m("SearchAttempts", {"items": list[SearchAttempt], "sites": list[SiteAttemptSummary]})
SearchTaskLog = _m("SearchTaskLog", {"id": int, "level": str, "stage": str, "message": str, "created_at": str})
SearchTaskStarted = _m("SearchTaskStarted", {"scope": (str | None, None), "parent_task_id": (int | None, None)}, base=FilmSearchStarted)
SearchTaskCancelled = _m("SearchTaskCancelled", {"id": int, "status": str})
SiteLocalStats = _m("SiteLocalStats", {"total": int, "succeeded": int, "success_rate": Number | None, "average_ms": int | None, "result_count": int, "last_attempt_at": str | None})
SiteAccountStats = _m("SiteAccountStats", {"uploaded": Number | None, "downloaded": Number | None, "ratio": Number | None, "bonus": Number | None, "seeding": Number | None, "checked_at": str | None, "error": str | None})
Site = _m("Site", {
    "id": int, "name": str, "adapter": str, "base_url": str, "api_key": str, "cookie": str, "user_agent": str,
    "priority": int, "timeout_seconds": int, "rss_url": str, "icon_url": str, "proxy": int,
    "limit_interval": int | None, "limit_count": int | None, "limit_gap": (int | None, None),
    "enabled": int, "search_enabled": int, "auto_paused_at": (str | None, None), "auto_paused_reason": (str | None, None),
    "supplement_only": int, "migration_note": str | None, "last_status": str, "last_message": str | None,
    "last_duration_ms": int | None, "last_tested_at": str | None, "verify_url": str | None,
    "cookie_updated_at": str | None, "cookie_source": Literal["cookiecloud", "manual", "moviepilot"] | None,
    "profile": str, "api_key_configured": bool, "cookie_configured": bool, "user_agent_configured": bool,
    "rss_url_configured": bool, "icon_endpoint": str, "local_stats": SiteLocalStats, "account_stats": SiteAccountStats,
})
SiteSecrets = _m("SiteSecrets", {"cookie": str, "api_key": str, "rss_url": str})
SiteSaved = _m("SiteSaved", {"id": int, "name": str, "adapter": str, "enabled": bool, "search_enabled": bool})
SiteCheck = _m("SiteCheck", {"id": int, "name": str, "ok": bool, "status": str, "duration_ms": int, "message": str})
SiteChecks = _m("SiteChecks", {"total": int, "ok": int, "results": list[SiteCheck]})
MoviePilotSitesSynced = _m("MoviePilotSitesSynced", {"ok": bool, "total": int, "sites": list[str], "skipped": (list[str], []), "cookiecloud_updated": int, "message": str})
CookieCloudSynced = _m("CookieCloudSynced", {"ok": bool, "updated": int, "unchanged": int, "sites": list[str], "missing": list[str], "message": str})
CookieSync = _m("CookieSync", {"at": str, "origin": str, "updated": list[str], "unchanged": int, "missing": list[str]})
CookieCloudStatus = _m("CookieCloudStatus", {
    "configured": bool, "key_valid": bool, "url_configured": bool, "url": str, "pull_interval_minutes": int,
    "last_sync": CookieSync | None, "failing_count": (int, 0), "retry_in_minutes": (int | None, None),
})
PlaylistRow = _m("PlaylistRow", {
    "id": int, "name": str, "position": int, "source_type": str | None, "source_url": str | None,
    "source_name": str | None, "last_synced_at": str | None, "created_at": str, "item_count": int,
    "recognized_count": int | None, "sync_enabled": int, "sync_interval_hours": int, "next_sync_at": str | None,
    "last_sync_status": str | None, "last_sync_message": str | None, "automation_enabled": int, "automation_batch_size": int,
})
ImportSample = _m("ImportSample", {"rank_no": int, "original_title": str, "chinese_title": (str | None, None), "year": (int | None, None)})
ImportPreview = _m("ImportPreview", {"name": str, "count": int, "source_type": str | None, "sample": list[ImportSample]})
PlaylistImported = _m("PlaylistImported", {"id": int, "name": str, "count": int, "recognition_task_id": int | None, "recognition_note": str | None})
PlaylistSynced = _m("PlaylistSynced", {"id": int, "added": int, "message": str, "trigger": str})
AutomationStarted = _m("AutomationStarted", {"id": int, "status": str, "message": str})
ProviderCheck = _m("ProviderCheck", {"ok": (bool | None, None), "configured": (bool | None, None), "message": (str | None, None)}, base=ExtraModel)
ConnectionStatus = _m("ConnectionStatus", {"ok": bool, "message": str, "version": str, "providers": dict[str, ProviderCheck]})
PublicSettings = _m("PublicSettings", {
    "mp_base_url": str, "mp_api_key": str, "mp_api_key_configured": bool, "mp_timeout_seconds": Number,
    "emby_base_url": str, "emby_api_key": str, "emby_api_key_configured": bool, "tmdb_api_key": str,
    "tmdb_api_key_configured": bool, "tmdb_language": str, "fanart_api_key": str, "fanart_api_key_configured": bool,
    "mdblist_api_key": str, "mdblist_api_key_configured": bool, "cookiecloud_url": str, "cookiecloud_url_configured": bool,
    "cookiecloud_key": str, "cookiecloud_key_configured": bool, "cookiecloud_password": str, "cookiecloud_password_configured": bool,
    "cookiecloud_interval_minutes": int, "outbound_proxy_configured": bool, "outbound_proxy_url_configured": bool,
    "outbound_proxy_url": str, "pt_proxy_enabled": bool, "tmdb_proxy_enabled": bool, "ai_base_url": str,
    "ai_api_key": str, "ai_api_key_configured": bool, "ai_model": str, "tr_base_url": str, "tr_username": str,
    "tr_username_configured": bool, "tr_password": str, "tr_password_configured": bool, "dashboard_random_posters": bool,
    "upgrade_enabled": bool, "search_slow_as_supplement": bool, "access_token_required": bool,
    "access_token_strength": Literal["missing", "weak", "strong"], "access_token_strength_enforced": bool,
})
ScoreLine = _m("ScoreLine", {"label": str, "score": int})
CandidateAnalysis = _m("CandidateAnalysis", {
    "ranking": int, "score": int, "breakdown": list[ScoreLine], "tier": int, "group": str | None,
    "resolution": str, "codec": str, "source": str, "recommendation": str, "reason": str, "manual": bool,
    "manual_reasons": list[str], "eligible": bool, "exclusion_reason": str | None,
    "profile_id": str | None, "profile_label": str | None,
})
ReleaseGroupCatalog = _m("ReleaseGroupCatalog", {"builtin_count": int, "custom_count": int, "merged_count": int, "builtin_names": list[str], "custom_rules": list[str]})
LogEvent = _m("LogEvent", {"ts": str, "level": str, "event": str}, base=ExtraModel)
BackupRecord = _m("BackupRecord", {"name": str, "kind": Literal["manual", "auto", "deploy"], "size": int, "created_at": str, "restorable": bool})
BackupCreated = _m("BackupCreated", {"name": str})
BackupRestored = _m("BackupRestored", {"restored": str, "safety_backup": str})
BackupsDeleted = _m("BackupsDeleted", {"deleted": int})
CompletionPart = _m("CompletionPart", {"tmdb_id": int, "title": str, "year": int | None, "state": CompletionState})
DirectorFilm = _m("DirectorFilm", {"votes": int}, base=CompletionPart)
CompletionCollection = _m("CompletionCollection", {"id": int, "name": str, "owned": int, "total": int, "missing": int, "parts": list[CompletionPart]})
CompletionCollections = _m("CompletionCollections", {"scanned": int, "total": int, "collections": list[CompletionCollection]})
DirectorMatch = _m("DirectorMatch", {"id": int, "name": str, "known_for": list[str]})
DirectorFilmography = _m("DirectorFilmography", {"id": int, "name": str, "owned": int, "total": int, "films": list[DirectorFilm]})
CompletionSkipped = _m("CompletionSkipped", {"tmdb_id": int, "reason": str})
CompletionAdded = _m("CompletionAdded", {"added": int, "task_id": int, "playlist_id": int, "skipped": list[CompletionSkipped]})
Ok = _m("Ok", {"ok": bool})
