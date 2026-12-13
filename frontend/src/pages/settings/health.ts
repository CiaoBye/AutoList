import { useCallback, useEffect, useMemo, useRef, useState } from "preact/hooks";
import { api, ApiError } from "../../api";
import { useLoad, type Loadable } from "../../hooks";
import type { CookieCloudStatus, LogEvent, ProviderStatus, RuntimeSettings, Site } from "../../types";
export const CHECKED_SERVICES = [
  { key: "moviepilot", label: "MoviePilot", role: "提交下载" },
  { key: "tmdb", label: "TMDB", role: "识别影片" },
  { key: "emby", label: "Emby", role: "确认入馆" },
  { key: "transmission", label: "Transmission", role: "下载进度" },
  { key: "fanart", label: "Fanart.tv", role: "海报优先来源" },
] as const;
export interface SettingsHealth {
  services: Loadable<Record<string, ProviderStatus>>; checkedAt: Date | null; sites: Loadable<Site[]>;
  cookiecloud: Loadable<CookieCloudStatus>; settings: Loadable<RuntimeSettings>; problems: Loadable<LogEvent[]>;
  recentProblems: LogEvent[]; failingServices: number; failingSites: Site[]; emptySites: Site[]; reloadAll: () => void;
}
export const isRecent = (ev: LogEvent): boolean => { const t = new Date(ev.ts).getTime(); return !Number.isNaN(t) && Date.now() - t < 86_400_000; };
export const isTrackedSite = (s: Site): boolean => Boolean(s.enabled && (s.search_enabled || s.auto_paused_at));
let lastServices: Record<string, ProviderStatus> | null = null;
function useServiceChecks(): Loadable<Record<string, ProviderStatus>> {
  const [data, setData] = useState<Record<string, ProviderStatus> | null>(lastServices);
  const [loading, setLoading] = useState(true);
  const runRef = useRef(0);
  const reload = useCallback(async () => {
    const run = ++runRef.current;
    setLoading(true);
    const merge = (part: Record<string, ProviderStatus>) => { if (run === runRef.current) setData((cur) => (lastServices = { ...(cur || {}), ...part })); };
    await Promise.all(CHECKED_SERVICES.map(async ({ key }) => {
      try { merge(await api<Record<string, ProviderStatus>>(`/api/settings/test?provider=${key}`, { method: "POST", timeoutMs: 45000 })); }
      catch (e) { merge({ [key]: { ok: false, configured: true, message: e instanceof ApiError ? e.message : "检测失败" } as ProviderStatus }); }
    }));
    if (run === runRef.current) setLoading(false);
  }, []);
  useEffect(() => { void reload(); return () => { runRef.current += 1; }; }, []);
  return { data, error: null, loading, reload };
}
export function useSettingsHealth(): SettingsHealth {
  const services = useServiceChecks();
  const sites = useLoad<Site[]>((signal) => api<Site[]>("/api/sites", { signal }), [], undefined, "sites");
  const cookiecloud = useLoad<CookieCloudStatus>((signal) => api<CookieCloudStatus>("/api/cookiecloud/status", { signal }), [], undefined, "cookiecloud");
  const settings = useLoad<RuntimeSettings>((signal) => api<RuntimeSettings>("/api/settings", { signal }), [], undefined, "settings");
  const problems = useLoad<LogEvent[]>((signal) => api<LogEvent[]>("/api/logs/events?limit=50&level=WARNING,ERROR", { signal }), [], undefined, "problems");
  const checkedAt = useMemo(() => (!services.loading && services.data ? new Date() : null), [services.loading]);
  const trackedSites = (sites.data || []).filter(isTrackedSite);
  return {
    services, checkedAt, sites, cookiecloud, settings, problems,
    recentProblems: (problems.data || []).filter(isRecent),
    failingServices: Object.values(services.data || {}).filter((i) => i.configured !== false && !i.ok).length,
    failingSites: trackedSites.filter((s) => s.last_status === "error"),
    emptySites: trackedSites.filter((s) => s.last_status === "empty"),
    reloadAll: () => { void services.reload(); void sites.reload(); void cookiecloud.reload(); void settings.reload(); void problems.reload(); },
  };
}
export const serviceDetail = (key: string, status: ProviderStatus | undefined): string => {
  if (!status) return "检测中……";
  if (status.configured === false) return "未配置";
  if (!status.ok) return String(status.message || "连接失败");
  if (key === "emby") return [status.server_name, status.version].filter(Boolean).map(String).join(" ");
  if (key === "transmission" && status.version) return String(status.version).split(" ")[0];
  if (key === "moviepilot") {
    const names = ((status.downloaders as { data?: { name?: string }[] } | undefined)?.data || []).map((i) => i.name).filter(Boolean);
    if (names.length) return `下载器 ${names.join("、")}`;
  }
  return "连接正常";
};
export const dotClass = (s: ProviderStatus | undefined) => (!s ? "dot-idle" : s.ok ? "dot-ok" : s.configured === false ? "dot-off" : "dot-bad");
