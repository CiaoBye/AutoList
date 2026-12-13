import { useEffect, useRef, useState } from "preact/hooks";
import { api, ApiError } from "../../api";
import { confirmDialog } from "../../components/ConfirmDialog";
import { DrawerLayer } from "../../components/DrawerLayer";
import { VerifyLink } from "../../components/VerifyLink";
import { formatSize, formatTime } from "../../format";
import { storageGet, storageSet, useAction, useEscClose } from "../../hooks";
import type { CookieCloudSynced, MoviePilotSitesSynced, Site, SiteCheck, SiteChecks, SiteSaved, SiteSecrets } from "../../types";
import { CookieCloudPanel } from "./CookieCloudPanel";
import { isTrackedSite, type SettingsHealth } from "./health";
import { SectionHead, SwitchRow, TextField } from "./shared";
const ADAPTER_LABELS: Record<string, string> = { mteam: "M-Team API", rss: "RSS 订阅", torznab: "Torznab" };
const PROFILE_LABELS: Record<string, string> = { nexusphp: "NexusPHP 页面", alt_layout: "NexusPHP 页面（专用规则）", official_api_site: "官方 API" };
const CONNECTION: Record<string, { label: string; className: string }> = {
  ok: { label: "正常", className: "st-in_library" }, slow: { label: "缓慢", className: "st-candidates" },
  empty: { label: "搜不到", className: "st-candidates" }, error: { label: "失败", className: "st-issue" }, untested: { label: "未检测", className: "st-unchecked" },
};
const STATUS_ORDER: Record<string, number> = { error: 0, empty: 1, slow: 2, untested: 3, ok: 4 };
const COOKIE_SOURCE_LABELS: Record<string, string> = { cookiecloud: "CookieCloud", manual: "手动填写", moviepilot: "从 MoviePilot 同步" };
type Filter = "all" | "search" | "error" | "empty" | "disabled";
const FILTERS: { id: Filter; label: string; dot?: string }[] = [
  { id: "all", label: "全部" }, { id: "search", label: "参与搜索" }, { id: "error", label: "失败", dot: "dot-bad" },
  { id: "empty", label: "搜不到", dot: "dot-warn" }, { id: "disabled", label: "已停用" },
];
const VIEW_KEY = "autolist.sites-view";
const participates = (s: Site) => Boolean(s.enabled && s.search_enabled);
const matchesFilter = (s: Site, f: Filter) =>
  f === "search" ? participates(s) : f === "error" ? isTrackedSite(s) && s.last_status === "error" : f === "empty" ? isTrackedSite(s) && s.last_status === "empty" : f === "disabled" ? !participates(s) : true;
const domain = (url: string) => url.replace(/^https?:\/\//, "").replace(/\/$/, "");
const parseLabel = (s: Site) => (s.adapter === "nexusphp" ? PROFILE_LABELS[s.profile] || s.profile : ADAPTER_LABELS[s.adapter] || s.adapter);
const officialApi = (s: Site) => s.adapter === "nexusphp" && s.profile === "official_api_site";
interface SiteForm {
  name: string; base_url: string; api_key: string; cookie: string; user_agent: string; priority: string; timeout_seconds: string;
  rss_url: string; icon_url: string; proxy: boolean; enabled: boolean; search_enabled: boolean; supplement_only: boolean; hit_and_run: boolean;
  limit_interval: string; limit_count: string; limit_gap: string;
}
type Secrets = { cookie: string; api_key: string; rss_url: string };
const emptyForm = (): SiteForm => ({
  name: "", base_url: "", api_key: "", cookie: "", user_agent: "", priority: "100", timeout_seconds: "30",
  rss_url: "", icon_url: "", proxy: true, enabled: true, search_enabled: true, supplement_only: false, hit_and_run: false, limit_interval: "", limit_count: "", limit_gap: "",
});
const formFromSite = (s: Site): SiteForm => ({
  name: s.name, base_url: s.base_url, api_key: "", cookie: "", user_agent: s.user_agent || "",
  priority: String(s.priority ?? 100), timeout_seconds: String(s.timeout_seconds ?? 30), rss_url: "",
  icon_url: s.icon_url && !s.icon_url.startsWith("data:") ? s.icon_url : "", proxy: Boolean(s.proxy),
  enabled: Boolean(s.enabled), search_enabled: Boolean(s.search_enabled), supplement_only: Boolean(s.supplement_only), hit_and_run: Boolean(s.hit_and_run),
  limit_interval: s.limit_interval ? String(s.limit_interval) : "", limit_count: s.limit_count ? String(s.limit_count) : "",
  limit_gap: s.limit_gap == null ? "" : String(s.limit_gap),
});
const positiveOrNull = (v: string) => { const n = Math.floor(Number(v)); return Number.isFinite(n) && n >= 1 ? n : null; };
const nonNegativeOrNull = (v: string) => { if (v.trim() === "") return null; const n = Math.floor(Number(v)); return Number.isFinite(n) && n >= 0 ? Math.min(3600, n) : null; };
const sitePayload = (f: SiteForm, site: Site | null, base: Secrets) => {
  const changed = (k: keyof Secrets) => f[k].trim() !== base[k];
  const cleared = (k: keyof Secrets) => f[k].trim() === "" && base[k] !== "";
  return {
    name: f.name.trim(), base_url: f.base_url.trim(), api_key: changed("api_key") ? f.api_key.trim() || null : null,
    cookie: changed("cookie") ? f.cookie.trim() || null : null, user_agent: f.user_agent.trim(),
    priority: Math.min(999, Math.max(1, Number(f.priority) || 100)), timeout_seconds: Math.min(300, Math.max(3, Number(f.timeout_seconds) || 30)),
    rss_url: changed("rss_url") ? f.rss_url.trim() : "", icon_url: f.icon_url.trim() || (site?.icon_url?.startsWith("data:") ? site.icon_url : ""),
    proxy: f.proxy, limit_interval: positiveOrNull(f.limit_interval), limit_count: positiveOrNull(f.limit_interval) ? positiveOrNull(f.limit_count) : null,
    limit_gap: nonNegativeOrNull(f.limit_gap), enabled: f.enabled, search_enabled: f.search_enabled, supplement_only: f.supplement_only, hit_and_run: f.hit_and_run,
    clear_api_key: cleared("api_key"), clear_cookie: cleared("cookie"), clear_rss_url: cleared("rss_url"),
  };
};
const testNote = (s: Site) => {
  if (!s.last_tested_at) return { text: "尚未检测", title: "" };
  const when = `检测于 ${formatTime(s.last_tested_at)}`;
  if (s.last_status === "error" || s.last_status === "empty") return { text: s.last_message || "", title: `${s.last_message || ""}\n${when}` };
  return { text: s.last_duration_ms ? `${(s.last_duration_ms / 1000).toFixed(1)} 秒` : "", title: when };
};
const cookieNote = (s: Site, missing: string[]) => {
  if (officialApi(s) || s.adapter !== "nexusphp") return { text: "不需要", title: "", warn: false };
  if (!s.cookie_configured) return { text: "未配置", title: "", warn: true };
  const title = s.cookie_updated_at ? `更新于 ${formatTime(s.cookie_updated_at)}` : "";
  return missing.includes(s.name) ? { text: "不在 CookieCloud 中", title, warn: true } : { text: COOKIE_SOURCE_LABELS[s.cookie_source || ""] || "已保存", title, warn: false };
};
const SiteIcon = ({ site }: { site: Site | null }) =>
  site ? <img class="site-icon" src={site.icon_endpoint} alt="" width="28" height="28" loading="lazy" /> : <span class="site-icon" aria-hidden="true" />;
function SiteDrawer({ site, onClose, onSaved }: { site: Site | null; onClose: () => void; onSaved: (id?: number) => Promise<void> }) {
  const baseSecrets = useRef<Secrets>({ cookie: "", api_key: "", rss_url: "" });
  const [secretsReady, setSecretsReady] = useState(!site);
  const initial = { ...(site ? formFromSite(site) : emptyForm()), ...baseSecrets.current };
  const [form, setForm] = useState<SiteForm>(initial);
  const [resetPending, setResetPending] = useState(false);
  const { busy, run } = useAction();
  const closeRef = useRef<HTMLButtonElement>(null);
  const dirty = JSON.stringify(form) !== JSON.stringify(initial);
  const dirtyRef = useRef(dirty); dirtyRef.current = dirty;
  const loadSecrets = async () => {
    if (!site) return;
    try {
      const v = await api<SiteSecrets>(`/api/sites/${site.id}/secrets`);
      baseSecrets.current = { cookie: v.cookie, api_key: v.api_key, rss_url: v.rss_url };
      setForm((c) => ({ ...c, ...baseSecrets.current }));
    } catch { /* fallback editable */ }
    setSecretsReady(true);
  };
  useEffect(() => { void loadSecrets(); }, [site?.id]);
  useEffect(() => { closeRef.current?.focus(); }, []);
  useEffect(() => {
    if (!resetPending || !site) return;
    setForm({ ...formFromSite(site), ...baseSecrets.current }); setResetPending(false); setSecretsReady(false); void loadSecrets();
  }, [site]);
  const close = async () => {
    if (dirtyRef.current && !(await confirmDialog({ title: "放弃未保存的修改？", message: "站点有未保存的修改，关闭后会丢失。", confirmText: "放弃并关闭", danger: true }))) return;
    onClose();
  };
  useEscClose(() => void close());
  const set = <K extends keyof SiteForm>(name: K, value: SiteForm[K]) => setForm((c) => ({ ...c, [name]: value }));
  const valid = Boolean(form.name.trim() && form.base_url.trim());
  const limitOn = form.limit_interval.trim() !== "" || form.limit_gap.trim() !== "";
  const account = site?.account_stats;
  const conn = site ? CONNECTION[site.last_status] || CONNECTION.untested : null;
  const submit = (e: Event) => {
    e.preventDefault();
    if (!valid) return;
    const body = sitePayload(form, site, baseSecrets.current);
    let savedId = site?.id;
    void run(
      async () => { const r = await (site ? api<SiteSaved>(`/api/sites/${site.id}`, { method: "PUT", body }) : api<SiteSaved>("/api/sites", { method: "POST", body })); savedId = r.id; return r; },
      site ? "站点已保存" : "站点已添加",
      async () => { setResetPending(true); await onSaved(savedId); },
    );
  };
  return (
    <DrawerLayer>
      <button class="drawer-backdrop" type="button" aria-label="关闭站点编辑" tabIndex={-1} onClick={close} />
      <aside class="drawer drawer-site site-dialog" role="dialog" aria-modal="true" aria-labelledby="site-drawer-title">
        <div class="site-drawer-head">
          <SiteIcon site={site} />
          <div class="site-drawer-title">
            <h2 id="site-drawer-title">{site ? site.name : "添加站点"}</h2>
            {site ? (
              <span class="site-drawer-meta">
                <span class={`badge ${conn?.className ?? ""}`}>{conn?.label}</span>
                <span class="muted">{domain(site.base_url)} · {parseLabel(site)}{site.last_tested_at && site.last_duration_ms ? ` · ${(site.last_duration_ms / 1000).toFixed(1)} 秒` : ""}</span>
              </span>
            ) : <span class="muted">填好地址与认证，保存后可以检测</span>}
          </div>
          <label class="site-head-switch">
            <span>启用</span>
            <input class="switch" type="checkbox" role="switch" checked={form.enabled} onChange={(e) => set("enabled", (e.target as HTMLInputElement).checked)} />
          </label>
          <button ref={closeRef} class="btn icon-btn" type="button" aria-label="关闭" onClick={close}>
            <svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true"><path d="M3 3l10 10M13 3L3 13" /></svg>
          </button>
        </div>
        <form class="site-drawer-form" onSubmit={submit}>
          <div class="site-drawer-body">
            {site ? (
              <>
                <section class="site-stats" aria-label="站点概况">
                  <span><strong class="num">{account?.uploaded == null ? "—" : formatSize(account.uploaded)}</strong><small>上传量</small></span>
                  <span><strong class="num">{account?.downloaded == null ? "—" : formatSize(account.downloaded)}</strong><small>下载量</small></span>
                  <span><strong class="num">{account?.ratio == null ? "—" : Number(account.ratio).toFixed(2)}</strong><small>分享率</small></span>
                  <span><strong class="num">{site.local_stats.success_rate == null ? "—" : `${site.local_stats.success_rate}%`}</strong><small>近 30 天搜索 {site.local_stats.total} 次</small></span>
                </section>
                {site.last_status === "error" || site.last_status === "empty" ? (
                  <span class="notice notice-bad">{site.last_message || conn?.label}{site.verify_url ? <VerifyLink url={site.verify_url} siteId={site.id} onChecked={() => void onSaved(site.id)} /> : null}</span>
                ) : null}
                {site.migration_note ? <span class="notice notice-bad">{site.migration_note}</span> : null}
                {account?.error ? <span class="muted site-drawer-note">账户统计：{account.error}</span> : null}
              </>
            ) : null}
            <div class="site-sections">
              <section class="site-block" aria-labelledby="site-basic">
                <h3 id="site-basic" class="site-block-title">基本</h3>
                <div class="field-stack">
                  <TextField label="名称" value={form.name} onInput={(v) => set("name", v)} />
                  <TextField label="站点地址" value={form.base_url} onInput={(v) => set("base_url", v)} placeholder="https://example.org" inputMode="url" />
                  <TextField label="图标地址（可选）" value={form.icon_url} onInput={(v) => set("icon_url", v)} placeholder="留空使用站点 favicon" inputMode="url" />
                  <div class="field-pair">
                    <TextField label="优先级（1 最高）" type="number" value={form.priority} onInput={(v) => set("priority", v)} />
                    <TextField label="超时（秒）" type="number" value={form.timeout_seconds} onInput={(v) => set("timeout_seconds", v)} />
                  </div>
                </div>
              </section>
              <section class="site-block" aria-labelledby="site-auth">
                <h3 id="site-auth" class="site-block-title">认证</h3>
                <div class="field-stack">
                  <label class="field">
                    <span>{site ? "Cookie" : "Cookie（NexusPHP 页面站点需要）"}</span>
                    <textarea rows={3} spellcheck={false} value={form.cookie} disabled={!secretsReady} placeholder={secretsReady ? "未设置" : "读取中…"} onInput={(e) => set("cookie", (e.target as HTMLTextAreaElement).value)} />
                  </label>
                  {(["api_key", "rss_url"] as const).map((k) => (
                    <label key={k} class="field">
                      <span>{k === "api_key" ? "API Key" : "RSS 地址"}</span>
                      <input type="text" spellcheck={false} autocomplete="off" value={form[k]} disabled={!secretsReady} placeholder={secretsReady ? "未设置" : "读取中…"} onInput={(e) => set(k, (e.target as HTMLInputElement).value)} />
                    </label>
                  ))}
                </div>
              </section>
              <section class="site-block" aria-labelledby="site-search">
                <h3 id="site-search" class="site-block-title">搜索</h3>
                <div class="card site-switches">
                  <SwitchRow label="参与资源搜索" checked={form.search_enabled} onChange={(v) => set("search_enabled", v)} />
                  {form.search_enabled ? <SwitchRow label="仅补缺" hint="其他站点搜完后再补搜" checked={form.supplement_only} onChange={(v) => set("supplement_only", v)} /> : null}
                  <SwitchRow label="全站 H&R" hint="开启后该站所有搜索结果均标记 HR" checked={form.hit_and_run} onChange={(v) => set("hit_and_run", v)} />
                  <SwitchRow label="限制访问频率" checked={limitOn} onChange={(v) => { set("limit_interval", v ? form.limit_interval || "30" : ""); set("limit_count", v ? form.limit_count || "1" : ""); set("limit_gap", v ? form.limit_gap || "3" : ""); }} />
                  {limitOn ? (
                    <div class="site-limit-grid">
                      <TextField label="单位周期（秒）" type="number" value={form.limit_interval} placeholder="0" onInput={(v) => set("limit_interval", v)} />
                      <TextField label="周期内访问次数" type="number" value={form.limit_count} placeholder="1" onInput={(v) => set("limit_count", v)} />
                      <TextField label="访问间隔（秒）" type="number" value={form.limit_gap} placeholder="3" onInput={(v) => set("limit_gap", v)} />
                    </div>
                  ) : null}
                  <SwitchRow label="使用代理访问" checked={form.proxy} onChange={(v) => set("proxy", v)} />
                </div>
              </section>
            </div>
          </div>
          <div class="site-drawer-foot">
            {site ? (
              <button class="btn btn-danger" type="button" disabled={busy} onClick={async () => {
                if (!(await confirmDialog({ title: `删除站点“${site.name}”？`, message: "搜索记录会保留，站点配置无法恢复。", confirmText: "删除", danger: true }))) return;
                void run(() => api(`/api/sites/${site.id}`, { method: "DELETE" }), "站点已删除", async () => { await onSaved(); onClose(); });
              }}>删除站点</button>
            ) : null}
            <span class="grow">{dirty ? <span class="service-row-dirty"><span class="dot dot-warn" aria-hidden="true" />有未保存的修改</span> : null}</span>
            {site ? (
              <button class="btn" type="button" disabled={busy} title={dirty ? "检测使用已保存的配置" : undefined} onClick={() => void run(() => api<SiteCheck>(`/api/sites/${site.id}/test`, { method: "POST", timeoutMs: 60000 }), (r) => r.message || "检测完成", () => onSaved(site.id))}>检测</button>
            ) : null}
            <button class="btn btn-primary" type="submit" disabled={busy || !valid || (site !== null && !dirty)}>{busy ? "处理中…" : site ? "保存" : "添加站点"}</button>
          </div>
        </form>
      </aside>
    </DrawerLayer>
  );
}
function SiteCard({ site, maxUp, maxDown, busy, missing, onEdit, onToggle, onCheck, onReload }: {
  site: Site; maxUp: number; maxDown: number; busy: boolean; missing: string[]; onEdit: () => void; onToggle: () => void; onCheck: () => void; onReload: () => void;
}) {
  const conn = CONNECTION[site.last_status] || CONNECTION.untested;
  const note = testNote(site);
  const cookie = cookieNote(site, missing);
  const acc = site.account_stats;
  const tone = !site.enabled ? "off" : site.last_status === "ok" ? "ok" : site.last_status === "error" ? "bad" : site.last_status === "untested" ? "idle" : "warn";
  const share = (v: number | null | undefined, max: number) => (v && max ? Math.max(2, Math.round((v / max) * 100)) : 0);
  return (
    <article class={`site-card is-${tone}`} onClick={onEdit}>
      <header class="site-card-head">
        <SiteIcon site={site} />
        <div class="site-card-title">
          <a class="site-name" href={site.base_url} target="_blank" rel="noopener noreferrer" title={`打开 ${site.name} 官网`} onClick={(e) => e.stopPropagation()}>{site.name}</a>
          <small>{domain(site.base_url)}</small>
        </div>
        <span class="site-card-switch" onClick={(e) => e.stopPropagation()}>
          {site.auto_paused_at ? <small class="site-supplement site-paused" title={`${site.auto_paused_reason ?? ""}，检测恢复后自动启用`}>已自动暂停</small> : null}
          {participates(site) && site.supplement_only ? <small class="site-supplement">仅补缺</small> : null}
          <input class="switch" type="checkbox" role="switch" aria-label={`${site.name} 参与搜索`} checked={participates(site)} disabled={busy || !site.enabled} onChange={onToggle} />
        </span>
      </header>
      <div class="site-card-tags">
        <span class="site-tag">{officialApi(site) ? "官方 API" : parseLabel(site)}</span>
        {site.hit_and_run ? <span class="site-tag is-warn">全站 HR</span> : null}
        {site.proxy ? <span class="site-tag is-accent">代理</span> : null}
        {!site.enabled ? <span class="site-tag">已停用</span> : null}
      </div>
      <div class="site-card-traffic">
        {([["is-up", "上传量", "↑", acc.uploaded, maxUp], ["is-down", "下载量", "↓", acc.downloaded, maxDown]] as const).map(([cls, t, arr, val, max]) => (
          <span key={cls} class={`site-meter ${cls}`} title={t}>
            <small>{arr}</small><span class="site-meter-bar"><span style={{ width: `${share(val, max)}%` }} /></span>
            <strong class="num">{val == null ? "—" : formatSize(val)}</strong>
          </span>
        ))}
      </div>
      <div class="site-card-status" title={note.title || undefined}>
        <span class={`badge ${conn.className}`}>{site.verify_url ? "需要人机验证" : conn.label}</span>
        {site.verify_url ? <span onClick={(e) => e.stopPropagation()}><VerifyLink url={site.verify_url} siteId={site.id} onChecked={onReload} /></span> : note.text ? <small class="site-note">{note.text}</small> : null}
      </div>
      <footer class="site-card-foot" onClick={(e) => e.stopPropagation()}>
        <small class="muted">
          {site.auto_paused_at ? `已自动暂停：${site.auto_paused_reason ?? "连续失败"}` : !participates(site) ? "不参与搜索" : site.local_stats.total ? `近 30 天 ${site.local_stats.success_rate ?? 0}% · ${site.local_stats.total} 次` : "近 30 天无搜索"}
          {cookie.warn ? <span class="text-warn"> · {cookie.text}</span> : null}
        </small>
        <span class="site-card-actions">
          <button type="button" class="btn btn-small" disabled={busy} onClick={onCheck}>检测</button>
          <button type="button" class="btn btn-small" onClick={onEdit}>编辑</button>
        </span>
      </footer>
    </article>
  );
}
export function Sites({ health }: { health: SettingsHealth }) {
  const sites = health.sites;
  const [filter, setFilter] = useState<Filter>("all");
  const [query, setQuery] = useState("");
  const [editing, setEditing] = useState<number | "new" | null>(null);
  const [view, setViewState] = useState<"cards" | "table">(() => (storageGet(VIEW_KEY) === "table" ? "table" : "cards"));
  const setView = (next: "cards" | "table") => { setViewState(next); storageSet(VIEW_KEY, next); };
  const { busy, run } = useAction();
  const [ccOpen, setCcOpen] = useState(false);
  const missing = health.cookiecloud.data?.last_sync?.missing || [];
  const syncAll = () => void run(
    async () => {
      const parts: string[] = [];
      try { parts.push((await api<MoviePilotSitesSynced>("/api/sites/sync-moviepilot", { method: "POST", timeoutMs: 120000 })).message); }
      catch (e) { parts.push(`MoviePilot 同步失败：${e instanceof ApiError ? e.message : "未知错误"}`); }
      if (health.cookiecloud.data?.configured) {
        try { parts.push((await api<CookieCloudSynced>("/api/sites/sync-cookiecloud", { method: "POST", timeoutMs: 60000 })).message || "已拉取站点 Cookie"); }
        catch (e) { parts.push(`CookieCloud 拉取失败：${e instanceof ApiError ? e.message : "未知错误"}`); }
      }
      return parts.filter(Boolean).join("；");
    },
    (m) => m,
    async () => { await sites.reload(); await health.cookiecloud.reload(); },
  );
  const needle = query.trim().toLowerCase();
  const all = sites.data || [];
  const list = all.filter((s) => matchesFilter(s, filter) && (!needle || s.name.toLowerCase().includes(needle) || s.base_url.toLowerCase().includes(needle)))
    .sort((a, b) => Number(!a.enabled) - Number(!b.enabled) || (STATUS_ORDER[a.last_status] ?? 3) - (STATUS_ORDER[b.last_status] ?? 3) || a.priority - b.priority || a.id - b.id);
  const counts = Object.fromEntries(FILTERS.map((f) => [f.id, all.filter((s) => matchesFilter(s, f.id)).length])) as Record<Filter, number>;
  const maxUp = Math.max(0, ...all.map((s) => s.account_stats.uploaded ?? 0));
  const maxDown = Math.max(0, ...all.map((s) => s.account_stats.downloaded ?? 0));
  const checkSite = (s: Site) => void run(() => api<SiteCheck>(`/api/sites/${s.id}/test`, { method: "POST", timeoutMs: 60000 }), (r) => r.message || "检测完成", () => sites.reload());
  const editingSite = typeof editing === "number" ? all.find((s) => s.id === editing) ?? null : null;
  const toggleSearch = (s: Site) => void run(
    () => api<SiteSaved>(`/api/sites/${s.id}`, { method: "PUT", body: sitePayload({ ...formFromSite(s), search_enabled: !s.search_enabled }, s, { cookie: "", api_key: "", rss_url: "" }) }),
    s.search_enabled ? `${s.name} 不再参与搜索` : `${s.name} 已参与搜索`,
    () => sites.reload(),
  );
  return (
    <div class="settings-form">
      <SectionHead title="站点" actions={
        <>
          <button class="btn" type="button" aria-expanded={ccOpen} onClick={() => setCcOpen(!ccOpen)} title="CookieCloud 的服务器地址、用户 KEY、加密密码与定时拉取间隔">连接设置</button>
          <button class="btn" type="button" disabled={busy} onClick={syncAll} title="从 MoviePilot 同步站点列表，并从 CookieCloud 拉取站点 Cookie">同步</button>
          <button class="btn" type="button" disabled={busy} onClick={() => void run(() => api<SiteChecks>("/api/sites/test", { method: "POST", timeoutMs: 180000 }), (r) => `检测完成：${r.ok} / ${r.total} 个可用`, () => sites.reload())}>{busy ? "处理中…" : "检测全部"}</button>
          <button class="btn btn-primary" type="button" onClick={() => setEditing("new")}>添加站点</button>
        </>
      } />
      <CookieCloudPanel health={health} open={ccOpen} />
      <div class="site-filters">
        <div class="chips" role="group" aria-label="筛选站点">
          {FILTERS.map((f) => (
            <button key={f.id} type="button" class="chip" aria-current={filter === f.id ? "true" : undefined} onClick={() => setFilter(f.id)}>
              {f.dot ? <span class={`dot ${f.dot}`} aria-hidden="true" /> : null}{f.label} <span class="count">{counts[f.id]}</span>
            </button>
          ))}
        </div>
        <input class="log-search" type="search" value={query} placeholder="查找站点" aria-label="查找站点" onInput={(e) => setQuery((e.target as HTMLInputElement).value)} />
        <div class="segmented" role="group" aria-label="显示方式">
          <button type="button" aria-pressed={view === "cards"} onClick={() => setView("cards")}>卡片</button>
          <button type="button" aria-pressed={view === "table"} onClick={() => setView("table")}>表格</button>
        </div>
      </div>
      {sites.error && !sites.data ? <div class="notice notice-bad" role="alert">站点读取失败：{sites.error.message}</div> : null}
      {!sites.data && !sites.error ? <p class="muted">正在读取站点……</p> : null}
      {sites.data && !list.length ? <div class="card empty"><strong>{all.length ? "没有符合条件的站点" : "还没有站点"}</strong><span>{all.length ? "换一个筛选或关键词。" : "可以从 MoviePilot 一键同步，或手动添加。"}</span></div> : null}
      {list.length && view === "cards" ? (
        <div class="site-grid">
          {list.map((s) => <SiteCard key={s.id} site={s} maxUp={maxUp} maxDown={maxDown} busy={busy} missing={missing} onEdit={() => setEditing(s.id)} onToggle={() => toggleSearch(s)} onCheck={() => checkSite(s)} onReload={() => void sites.reload()} />)}
        </div>
      ) : null}
      {list.length && view === "table" ? (
        <div class="card site-table-card">
          <table class="site-table">
            <thead>
              <tr>
                <th scope="col">站点</th><th scope="col">检测</th><th scope="col" class="site-col-detail">近 30 天搜索</th>
                <th scope="col" class="site-col-detail">分享率</th><th scope="col" class="site-col-detail">Cookie</th>
                <th scope="col">参与搜索</th><th scope="col" class="site-col-edit"><span class="visually-hidden">编辑</span></th>
              </tr>
            </thead>
            <tbody>
              {list.map((s) => {
                const conn = CONNECTION[s.last_status] || CONNECTION.untested;
                const cookie = cookieNote(s, missing);
                const note = testNote(s);
                return (
                  <tr key={s.id} class={s.enabled ? undefined : "is-disabled"} onClick={() => setEditing(s.id)}>
                    <td><span class="site-cell"><SiteIcon site={s} /><span class="site-cell-text">
                      <a class="site-name" href={s.base_url} target="_blank" rel="noopener noreferrer" title={`打开 ${s.name} 官网`} onClick={(e) => e.stopPropagation()}>{s.name}</a>
                      <small>{officialApi(s) ? "官方 API" : parseLabel(s)} · {domain(s.base_url)}{s.hit_and_run ? " · 全站 HR" : ""}{s.enabled ? "" : " · 已停用"}</small>
                    </span></span></td>
                    <td><span class="site-status" title={note.title || undefined}>
                      <span class={`badge ${conn.className}`}>{s.verify_url ? "需要人机验证" : conn.label}</span>
                      {s.verify_url ? <VerifyLink url={s.verify_url} siteId={s.id} onChecked={() => void sites.reload()} /> : note.text ? <small class="site-note">{note.text}</small> : null}
                    </span></td>
                    <td class="site-col-detail num">{participates(s) && s.local_stats.total ? `${s.local_stats.success_rate ?? 0}% · ${s.local_stats.total} 次` : "—"}</td>
                    <td class="site-col-detail num">{s.account_stats.ratio == null ? "—" : Number(s.account_stats.ratio).toFixed(2)}</td>
                    <td class="site-col-detail"><small class={`site-note${cookie.warn ? " text-warn" : ""}`} title={cookie.title || undefined}>{cookie.text}</small></td>
                    <td class="site-col-switch" onClick={(e) => e.stopPropagation()}>
                      {s.auto_paused_at ? <small class="site-supplement site-paused" title={`${s.auto_paused_reason ?? ""}，检测恢复后自动启用`}>已自动暂停</small> : null}
                      {participates(s) && s.supplement_only ? <small class="site-supplement">仅补缺</small> : null}
                      <input class="switch" type="checkbox" role="switch" aria-label={`${s.name} 参与搜索`} checked={participates(s)} disabled={busy || !s.enabled} onChange={() => toggleSearch(s)} />
                    </td>
                    <td class="site-col-edit"><button type="button" class="site-edit" onClick={(e) => { e.stopPropagation(); setEditing(s.id); }}>编辑</button></td>
                  </tr>
                );
              })}
            </tbody>
          </table>
          <div class="site-table-foot muted">按检测结果排序：失败与搜不到在前，停用的站点在最后。</div>
        </div>
      ) : null}
      {editing !== null ? (
        <SiteDrawer key={String(editing)} site={editing === "new" ? null : editingSite} onClose={() => setEditing(null)} onSaved={async (id) => { await sites.reload(); if (editing === "new") setEditing(id ?? null); }} />
      ) : null}
    </div>
  );
}
