import { useEffect, useState } from "preact/hooks";
import { api } from "../api";
import { Poster } from "../components/Poster";
import { ListSkeleton } from "../components/Skeleton";
import { EmptyState, ErrorNotice } from "../components/StateViews";
import { SyncButton } from "../components/SyncButton";
import { formatEta, formatRate, formatSize, formatTime } from "../format";
import { useLoad } from "../hooks";
import { href, navigate, type Route } from "../router";
import type { DownloadItem, DownloadsPage } from "../types";
type State = DownloadItem["state"];
type Filter = "all" | "active" | "queued" | "stalled" | "paused" | "error" | "tracker" | "seeding" | "completed";
type Kind = "movie" | "tv";
const STATE_LABELS: Record<State, { label: string; className: string }> = {
  downloading: { label: "下载中", className: "is-ok" }, checking: { label: "校验中", className: "" },
  stalled: { label: "停滞", className: "is-warn" }, error: { label: "出错", className: "is-bad" },
  queued: { label: "排队中", className: "" }, paused: { label: "已暂停", className: "is-warn" },
  seeding: { label: "做种中", className: "is-done" }, completed: { label: "已完成", className: "is-done" },
};
const FILTERS: { id: Filter; label: string; states: State[]; match?: (item: DownloadItem) => boolean }[] = [
  { id: "all", label: "全部", states: [] }, { id: "active", label: "下载中", states: ["downloading", "checking"] },
  { id: "queued", label: "排队", states: ["queued"] }, { id: "stalled", label: "停滞", states: ["stalled"] },
  { id: "paused", label: "暂停", states: ["paused"] }, { id: "error", label: "出错", states: ["error"] },
  { id: "tracker", label: "Tracker 异常", states: [], match: (i) => Boolean(i.tracker_error) },
  { id: "seeding", label: "做种", states: ["seeding"] }, { id: "completed", label: "已完成", states: ["completed"] },
];
const KINDS: { id: Kind; label: string }[] = [{ id: "movie", label: "影片" }, { id: "tv", label: "剧集" }];
const PAGE_SIZES = [10, 20, 50, 100];
const DEFAULT_PAGE_SIZE = 20;
const kindOf = (i: DownloadItem): Kind => (i.media_type === "tv" ? "tv" : "movie");
const posterSeed = (h: string) => parseInt(h.slice(0, 6), 16) || 0;
const matches = (item: DownloadItem, filter: Filter, kind: Kind, query: string): boolean => {
  if (kindOf(item) !== kind) return false;
  const entry = FILTERS.find((e) => e.id === filter);
  if (entry?.match && !entry.match(item)) return false;
  if (entry?.states.length && !entry.states.includes(item.state)) return false;
  return !query || `${item.film_title || ""} ${item.name} ${item.site || ""}`.toLowerCase().includes(query.toLowerCase());
};
function DownloadRow({ item }: { item: DownloadItem }) {
  const st = STATE_LABELS[item.state];
  const moving = item.state === "downloading";
  const done = item.state === "seeding" || item.state === "completed";
  const facts = [
    `${item.percent}%`, item.size ? `${formatSize(item.downloaded)} / ${formatSize(item.size)}` : null,
    moving ? `↓ ${formatRate(item.rate_down)}` : null, item.rate_up ? `↑ ${formatRate(item.rate_up)}` : null,
    moving ? formatEta(item.eta_seconds) : null, done ? null : `${item.seeders} 个做种者`, item.ratio != null ? `分享率 ${item.ratio}` : null,
  ].filter(Boolean);
  return (
    <li class={`download-row ${st.className}`}>
      {item.film_id ? (
        <a class="download-poster" href={href(`/films/${item.film_id}`)} aria-label={`打开《${item.film_title}》详情`}><Poster id={item.film_id} title={item.film_title || item.name} url={item.poster_url} /></a>
      ) : item.film_title ? (
        <span class="download-poster"><Poster id={posterSeed(item.hash)} title={item.film_title} url={item.poster_url} /></span>
      ) : (
        <span class="download-poster download-poster-empty" aria-hidden="true"><svg viewBox="0 0 22 22" width="22" height="22"><path d="M11 3v11 M6 9l5 5 5-5 M4 19h14" fill="none" stroke="currentColor" stroke-width="1.6" /></svg></span>
      )}
      <div class="download-main">
        <div class="download-title">
          {item.film_id ? (
            <a href={href(`/films/${item.film_id}`)}><strong>{item.film_title}</strong>{item.film_year ? <span class="muted"> · {item.film_year}</span> : null}</a>
          ) : item.film_title ? (
            <span><strong>{item.film_title}</strong>{item.film_year ? <span class="muted"> · {item.film_year}</span> : null}<span class="download-tag">{item.media_type === "tv" ? "剧集" : "不在片单"}</span></span>
          ) : (
            <span><strong class="mono download-name">{item.name}</strong>{item.media_type === "tv" ? <span class="download-tag">剧集</span> : null}</span>
          )}
          <span class={`download-state ${st.className}`}>{st.label}</span>
        </div>
        {item.film_title ? <span class="download-name mono muted">{item.name}</span> : null}
        {!done ? <span class="transfer-bar" role="progressbar" aria-valuemin={0} aria-valuemax={100} aria-valuenow={item.percent} aria-label="下载进度"><span style={{ width: `${Math.min(100, Math.max(0, item.percent))}%` }} /></span> : null}
        <span class="download-facts">
          {item.site ? <span class="download-site">{item.site}</span> : null}
          {item.hit_and_run ? <span class="tag tag-hr" title="存在 H&R 保种要求，需达标方可退场">HR</span> : null}
          <span class="mono">{facts.join(" · ")}</span>
          {item.added_at ? <span class="muted">添加于 {formatTime(item.added_at)}</span> : null}
        </span>
        {item.error ? <span class="notice notice-bad download-error">Transmission 报错：{item.error}</span> : null}
        {item.tracker_error ? <span class="download-tracker" title="Tracker 返回了错误，多是站点临时不可用，不影响做种">Tracker {item.tracker_error}</span> : null}
      </div>
    </li>
  );
}
export function Downloads({ route }: { route: Route }) {
  const filter = (FILTERS.find((e) => e.id === route.query.get("state"))?.id || "all") as Filter;
  const kind: Kind = route.query.get("kind") === "tv" ? "tv" : "movie";
  const query = route.query.get("q") || "";
  const sizeParam = Number(route.query.get("size"));
  const pageSize = PAGE_SIZES.includes(sizeParam) ? sizeParam : DEFAULT_PAGE_SIZE;
  const pageParam = Math.max(1, Number(route.query.get("page")) || 1);
  const [search, setSearch] = useState(query);
  useEffect(() => setSearch(query), [query]);
  const page = useLoad<DownloadsPage>(
    (signal) => api<DownloadsPage>("/api/downloads", { signal, timeoutMs: 20000 }),
    [],
    (d) => (d?.items.some((i) => ["downloading", "checking", "queued", "stalled"].includes(i.state)) ? 5000 : 30000),
    "downloads",
  );
  const data = page.data;
  const items = data?.items || [];
  const filtered = items.filter((i) => matches(i, filter, kind, query));
  const pages = Math.max(1, Math.ceil(filtered.length / pageSize));
  const current = Math.min(pageParam, pages);
  const visible = filtered.slice((current - 1) * pageSize, current * pageSize);
  const link = (ch: { state?: Filter; kind?: Kind; q?: string; page?: number; size?: number }) => {
    const ns = ch.state ?? filter, nk = ch.kind ?? kind, nz = ch.size ?? pageSize;
    return href("/downloads", { state: ns === "all" ? null : ns, kind: nk === "movie" ? null : nk, q: (ch.q ?? query).trim() || null, size: nz === DEFAULT_PAGE_SIZE ? null : nz, page: ch.page && ch.page > 1 ? ch.page : null });
  };
  const counts = data?.summary?.counts || {};
  const kindItems = items.filter((i) => kindOf(i) === kind);
  const countFor = (e: (typeof FILTERS)[number]) => (e.match ? kindItems.filter(e.match).length : e.states.length ? kindItems.filter((i) => e.states.includes(i.state)).length : kindItems.length);
  const attention = (counts.stalled || 0) + (counts.error || 0) + (counts.paused || 0);
  return (
    <main class="page page-reading">
      <div class="page-head">
        <h1>在途</h1><span class="grow" /><SyncButton onDone={() => page.reload()} />
        {data?.checked_at ? (
          <span class="download-head-meta">
            更新于 {formatTime(data.checked_at)}
            {data.web_url ? (
              <><span aria-hidden="true">·</span><a href={data.web_url} target="_blank" rel="noopener noreferrer" title="暂停、删除等操作在 Transmission 里做">打开 Transmission<svg viewBox="0 0 12 12" width="11" height="11" aria-hidden="true"><path d="M4 2h6v6 M10 2 3 9" fill="none" stroke="currentColor" stroke-width="1.4" /></svg></a></>
            ) : null}
          </span>
        ) : null}
      </div>
      {page.error && !data ? <ErrorNotice message={`下载状态读取失败：${page.error.message}`} onRetry={() => void page.reload()} /> : null}
      {!data && !page.error ? <ListSkeleton rows={6} /> : null}
      {data && !data.configured ? <EmptyState title="还没有配置 Transmission" description="配置后，这里会显示 Transmission 里全部种子的实时状态。"><a class="btn btn-primary" href={href("/settings/services")}>去服务连接</a></EmptyState> : null}
      {data?.error && data.configured ? <ErrorNotice message={data.error} onRetry={() => void page.reload()} /> : null}
      {data?.summary ? (
        <>
          <section class="card download-summary" aria-label="下载概况">
            <span><strong class="num">↓ {formatRate(data.summary.download_bps)}</strong><small>下载速度</small></span>
            <span><strong class="num">↑ {formatRate(data.summary.upload_bps)}</strong><small>上传速度</small></span>
            <span><strong class="num">{(counts.downloading || 0) + (counts.checking || 0)}</strong><small>下载中</small></span>
            <span><strong class="num">{counts.queued || 0}</strong><small>排队</small></span>
            <span class={attention ? "is-warn" : undefined}><strong class="num">{attention}</strong><small>停滞 / 暂停 / 出错</small></span>
            <span><strong class="num">{counts.seeding || 0}</strong><small>做种</small></span>
            <span><strong class="num">{data.summary.free_bytes == null ? "—" : formatSize(data.summary.free_bytes)}</strong><small>剩余空间</small></span>
          </section>
          <div class="download-toolbar">
            <div class="chips" role="group" aria-label="按下载状态筛选">
              {FILTERS.filter((e) => e.id === "all" || e.id === filter || countFor(e) > 0).map((e) => (
                <a key={e.id} class={`chip${(e.id === "stalled" || e.id === "error") && countFor(e) ? " chip-issue" : ""}${e.id === "tracker" && countFor(e) ? " chip-upgrade" : ""}`} aria-current={filter === e.id ? "true" : undefined} href={link({ state: e.id, page: 1 })}>
                  {e.label} <span class="count">{countFor(e)}</span>
                </a>
              ))}
            </div>
            <div class="download-toolbar-end">
              <div class="segmented" role="group" aria-label="影片与剧集">
                {KINDS.map((k) => <button key={k.id} type="button" aria-pressed={kind === k.id} onClick={() => navigate(link({ kind: k.id, state: "all", page: 1 }), true)}>{k.label} <span class="count">{items.filter((i) => kindOf(i) === k.id).length}</span></button>)}
              </div>
              <label class="download-search">
                <svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><circle cx="7" cy="7" r="4.5" fill="none" stroke="currentColor" stroke-width="1.5" /><path d="m10.5 10.5 3 3" stroke="currentColor" stroke-width="1.5" /></svg>
                <input type="search" value={search} placeholder="查找片名、种子或站点" aria-label="查找下载" onInput={(e) => { const v = (e.target as HTMLInputElement).value; setSearch(v); navigate(link({ q: v }), true); }} />
              </label>
            </div>
          </div>
          {!filtered.length ? <EmptyState title={items.length ? (kindItems.length ? "没有符合条件的下载" : kind === "tv" ? "没有剧集下载" : "没有影片下载") : "Transmission 里还没有种子"} description={items.length ? "换个筛选条件，或清空搜索词。" : "在 MoviePilot 提交下载后，这里会显示进度。"} /> : null}
        </>
      ) : null}
      {visible.length ? <ul class="card download-list">{visible.map((i) => <DownloadRow key={i.hash || i.name} item={i} />)}</ul> : null}
      {filtered.length > PAGE_SIZES[0] ? (
        <nav class="pager download-pager" aria-label="分页">
          <span class="muted">第 {current} / {pages} 页 · 共 {filtered.length} 个</span>
          <label class="download-size">每页<select value={String(pageSize)} onChange={(e) => navigate(link({ size: Number((e.target as HTMLSelectElement).value), page: 1 }))}>{PAGE_SIZES.map((s) => <option key={s} value={String(s)}>{s}</option>)}</select></label>
          <span class="actions">
            <a class={`btn${current <= 1 ? " is-disabled" : ""}`} aria-disabled={current <= 1} href={link({ page: Math.max(1, current - 1) })}>上一页</a>
            <a class={`btn${current >= pages ? " is-disabled" : ""}`} aria-disabled={current >= pages} href={link({ page: Math.min(pages, current + 1) })}>下一页</a>
          </span>
        </nav>
      ) : null}
    </main>
  );
}
