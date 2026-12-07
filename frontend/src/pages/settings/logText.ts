import type { LogEvent } from "../../types";

export const EVENT_LABELS: Record<string, string> = {
  movie_search_summary: "电影搜索摘要", search_task_finished: "寻片任务结束", site_search_failed: "站点搜索失败", download_submit: "提交下载",
  cookiecloud_sync: "CookieCloud 同步", scheduler_cookiecloud_synced: "定时拉取 Cookie", scheduler_cookiecloud_sync_failed: "定时拉取 Cookie 失败",
  cookiecloud_expired_refreshed: "Cookie 失效后重新拉取", cookiecloud_expired_refresh_failed: "Cookie 失效后拉取失败", site_cookie_refreshed: "单站 Cookie 刷新",
  moviepilot_sites_synced: "从 MoviePilot 同步站点", settings_saved: "保存设置", sites_tested: "站点检测", site_added: "新增站点", site_updated: "更新站点",
  site_deleted: "删除站点", playlist_imported: "导入片单", playlist_synced: "片单来源同步", playlist_sync_failed: "片单同步失败",
  scheduler_playlist_sync_failed: "定时片单同步失败", scheduler_tick_failed: "定时调度异常", recognition_finished: "TMDB 识别结束",
  library_scan_auto_trigger_failed: "自动刷新 Emby 状态失败", film_reidentified: "修正识别", unhandled_server_error: "服务端异常",
};

export type LevelName = "INFO" | "WARNING" | "ERROR";
export const levelOf = (ev: LogEvent): LevelName => { const l = String(ev.level || "INFO").toUpperCase(); return l === "ERROR" || l === "WARNING" ? l : "INFO"; };
export const LEVEL_TEXT: Record<LevelName, string> = { INFO: "信息", WARNING: "警告", ERROR: "错误" };
export const LEVEL_CLASS: Record<LevelName, string> = { INFO: "st-missing", WARNING: "st-candidates", ERROR: "st-issue" };
export const eventLabel = (ev: LogEvent): string => EVENT_LABELS[ev.event] || ev.event;

export const describe = (ev: LogEvent): string => {
  const t = (k: string) => (ev[k] === undefined || ev[k] === null ? "" : String(ev[k]));
  return [
    t("movie") && `${t("movie")}${t("rank") ? ` #${t("rank")}` : ""}`,
    t("site") && `站点 ${t("site")}`,
    t("detail") || t("reason"),
    t("status") && `状态 ${t("status")}`,
    t("results") && `返回 ${t("results")} 条`,
    t("kept") && `保留 ${t("kept")} 个`,
    t("submitted") && `提交 ${t("submitted")}`,
    t("skipped") && `跳过 ${t("skipped")}`,
    t("error"),
  ].filter(Boolean).join(" · ");
};

const pad = (n: number) => String(n).padStart(2, "0");
export const clock = (v: string): string => { const d = new Date(v); return Number.isNaN(d.getTime()) ? v : `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`; };
export const dayLabel = (v: string): string => {
  const d = new Date(v);
  if (Number.isNaN(d.getTime())) return "时间未知";
  const start = (x: Date) => new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime();
  const diff = Math.round((start(new Date()) - start(d)) / 86_400_000);
  const text = `${d.getMonth() + 1} 月 ${d.getDate()} 日`;
  return diff === 0 ? `今天 · ${text}` : diff === 1 ? `昨天 · ${text}` : text;
};
export const shortStamp = (v: string): string => { const l = dayLabel(v); return l.startsWith("今天") ? clock(v).slice(0, 5) : l.startsWith("昨天") ? "昨天" : l; };
