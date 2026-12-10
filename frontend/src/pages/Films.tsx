import { useEffect, useLayoutEffect, useRef, useState } from "preact/hooks";
import { api } from "../api";
import { ImportDialog } from "../components/ImportDialog";
import { Poster } from "../components/Poster";
import { PosterSkeletons } from "../components/Skeleton";
import { EmptyState, ErrorNotice } from "../components/StateViews";
import { IssueBadges, StatusBadge } from "../components/StatusBadge";
import { forgetCurrentPlaylist, readCurrentPlaylist, rememberCurrentPlaylist } from "../currentPlaylist";
import { useAction, useLoad, useToast } from "../hooks";
import { href, navigate, type Route } from "../router";
import { ISSUE_LABELS, STATUS_LABELS, UPGRADE_ISSUES } from "../status";
import type { FilmIssue, FilmPage, FilmsUpgradeStarted, FilmStatus, SearchTaskStarted } from "../types";
import { FilmDrawer } from "./FilmDrawer";
import { startBatchSearch } from "./Home";
const PAGE_SIZE = 120;
const ALWAYS_SHOWN: FilmStatus[] = ["missing", "in_library"];
const FILTER_ORDER: FilmStatus[] = ["missing", "candidates", "selected", "searching", "downloading", "in_library", "unrecognized", "unchecked"];
const ISSUES: FilmIssue[] = ["no_eligible", "submit_failed", "context_expired", "download_stalled", "organize_failed", "upgrade_ready", "upgradable", "duplicate"];
const UPGRADE_BATCH_MAX = 20;
const TIERS = ["2160", "1080", "720", "480", "unknown"] as const;
type View = "grid" | "list";
export function Films({ route }: { route: Route }) {
  const toast = useToast();
  const { busy, run } = useAction();
  const playlistParam = route.query.get("playlist");
  const showAll = playlistParam === "all";
  const playlist = showAll ? null : playlistParam ?? readCurrentPlaylist();
  const status = route.query.get("status") || "all";
  const query = route.query.get("q") || "";
  const page = Math.max(1, Number(route.query.get("page") || 1));
  const view: View = route.query.get("view") === "list" ? "list" : "grid";
  const [draft, setDraft] = useState(query);
  const [importing, setImporting] = useState(false);
  const [range, setRange] = useState({ start: "", end: "" });
  const [picked, setPicked] = useState<number[]>([]);
  const [openPanel, setOpenPanel] = useState<"filters" | "range" | null>(null);
  const filtersRef = useRef<HTMLDetailsElement>(null);
  const rangeRef = useRef<HTMLDetailsElement>(null);
  const debounce = useRef<number | undefined>(undefined);
  const params = { playlist: showAll ? "all" : playlist, status: status === "all" ? null : status, q: query || null, view: view === "grid" ? null : view };
  const listHref = (overrides: Record<string, string | number | null>) => href("/films", { ...params, page: page > 1 ? page : null, ...overrides });
  const paramsRef = useRef(params); paramsRef.current = params;
  const films = useLoad<FilmPage>(
    (signal) => {
      const search = new URLSearchParams({ status, page: String(page), page_size: String(PAGE_SIZE) });
      if (playlist) search.set("playlist_id", playlist);
      if (query) search.set("q", query);
      return api<FilmPage>(`/api/films?${search.toString()}`, { signal });
    },
    [playlist, status, query, page],
    (d) => (d && d.counts.searching > 0 ? 5000 : null),
    `films:${playlist}:${status}:${query}:${page}`,
  );
  useEffect(() => setDraft(query), [query]);
  // 两个筛选面板互斥：点外部、按 Escape 或选完筛选项都会收起。
  useLayoutEffect(() => {
    if (!openPanel) return;
    const el = openPanel === "filters" ? filtersRef.current : rangeRef.current;
    const onPointer = (e: MouseEvent) => { if (el && e.target instanceof Node && !el.contains(e.target)) setOpenPanel(null); };
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape") { setOpenPanel(null); el?.querySelector("summary")?.focus(); } };
    document.addEventListener("mousedown", onPointer);
    document.addEventListener("keydown", onKey);
    return () => { document.removeEventListener("mousedown", onPointer); document.removeEventListener("keydown", onKey); };
  }, [openPanel]);
  useEffect(() => () => window.clearTimeout(debounce.current), []);
  const basePath = route.filmId !== null ? `/films/${route.filmId}` : "/films";
  useEffect(() => {
    if (!playlistParam && films.error?.status === 404 && readCurrentPlaylist()) {
      forgetCurrentPlaylist(); navigate(href(basePath, { ...params, playlist: null, page: null }), true);
    }
  }, [films.error]);
  useEffect(() => {
    const first = films.data?.playlists[0]?.id;
    if (!showAll && !playlist && first) { rememberCurrentPlaylist(first); navigate(href(basePath, { ...params, playlist: first, page: null }), true); }
  }, [films.data, showAll, playlist]);
  const onSearchInput = (value: string) => {
    setDraft(value); window.clearTimeout(debounce.current);
    debounce.current = window.setTimeout(() => navigate(href("/films", { ...paramsRef.current, q: value.trim() || null, page: null }), true), 300);
  };
  const data = films.data;
  const playlistId = playlist ? Number(playlist) : data?.playlists[0]?.id ?? null;
  const counts = data?.counts;
  const issueKeys = ISSUES.filter((i) => (counts?.[`issue:${i}`] ?? 0) > 0);
  const watchKeys = (counts?.["watch:watched"] ?? 0) > 0 || status.startsWith("watch:") ? (["watch:unwatched", "watch:watched"] as const) : [];
  const tierKeys = TIERS.filter((t) => (counts?.[`tier:${t}`] ?? 0) > 0);
  const activeSecondary = !counts ? null
    : status.startsWith("issue:") ? { label: ISSUE_LABELS[status.slice(6) as FilmIssue] ?? "标记", count: counts[status] ?? 0 }
    : status.startsWith("watch:") ? { label: status === "watch:watched" ? "已看" : "未看", count: counts[status] ?? 0 }
    : status.startsWith("tier:") ? { label: status === "tier:unknown" ? "画质 未知" : `画质 ${status.slice(5)}p`, count: counts[status] ?? 0 }
    : null;
  const runRange = (e: Event) => {
    e.preventDefault();
    const start = Number(range.start), end = Number(range.end || range.start);
    if (!playlistId || !start || !end) return;
    if (end < start) { toast.show("结束序号不能小于起始序号"); return; }
    setOpenPanel(null);
    void run(() => api<SearchTaskStarted>("/api/search-tasks", { method: "POST", body: { playlist_id: playlistId, scope: "range", range_start: start, range_end: end } }), (r) => `已开始为序号 ${start}–${end} 寻片（${r.total} 部）`, () => films.reload());
  };
  const upgradeMode = status === "issue:upgradable";
  const pageIds = data?.items.map((f) => f.id) ?? [];
  const selected = picked.filter((id) => pageIds.includes(id));
  const togglePick = (id: number) => {
    if (!selected.includes(id) && selected.length >= UPGRADE_BATCH_MAX) { toast.show(`一次最多选 ${UPGRADE_BATCH_MAX} 部`); return; }
    setPicked((c) => (c.includes(id) ? c.filter((x) => x !== id) : [...c, id]));
  };
  const openFilm = (id: number) => navigate(href(`/films/${id}`, { ...params, page: page > 1 ? page : null }));
  return (
    <main class="page">
      <div class="page-head">
        <h1>书目</h1>
        {data && data.playlists.length > 1 ? (
          <select class="page-head-select" aria-label="片单" value={showAll ? "all" : playlist || ""} onChange={(e) => { const v = (e.target as HTMLSelectElement).value; rememberCurrentPlaylist(v); navigate(href("/films", { ...params, playlist: v, page: null })); }}>
            <option value="all">全部片单</option>
            {data.playlists.map((p) => <option key={p.id} value={String(p.id)}>{p.name} · {p.item_count} 部</option>)}
          </select>
        ) : data?.playlists[0] ? <span class="page-head-sub">{data.playlists[0].name} · {data.playlists[0].item_count} 部</span> : null}
        <span class="grow" />
        <a class="btn" href={href("/complete")} title="已入馆影片所属系列、导演作品里还缺的影片">补全</a>
        <button class="btn" type="button" onClick={() => setImporting(true)}>导入片单</button>
        <button class="btn btn-primary" type="button" disabled={busy || !playlistId || !counts?.missing || (counts?.searching ?? 0) > 0}
          onClick={() => playlistId && void run(() => startBatchSearch(playlistId), (r) => `已开始为 ${r.total} 部缺片寻片`, () => films.reload())}>
          {(counts?.searching ?? 0) > 0 ? "寻片进行中" : "为缺片寻片"}
        </button>
      </div>
      <div class="toolbar films-toolbar">
        {counts ? (
          <div class="chips" role="group" aria-label="按状态筛选">
            <a class="chip" aria-current={status === "all" ? "true" : undefined} href={href("/films", { ...params, status: null, page: null })}>全部 <span class="count">{counts.all}</span></a>
            {FILTER_ORDER.filter((s) => ALWAYS_SHOWN.includes(s) || counts[s] > 0).map((s) => (
              <a key={s} class="chip" aria-current={status === s ? "true" : undefined} href={href("/films", { ...params, status: s, page: null })}>{STATUS_LABELS[s]} <span class="count">{counts[s]}</span></a>
            ))}
            {activeSecondary ? (
              <a class="chip" aria-current="true" href={href("/films", { ...params, status: null, page: null })} title={`取消“${activeSecondary.label}”筛选`}>{activeSecondary.label} <span class="count">{activeSecondary.count}</span> ×</a>
            ) : null}
            {issueKeys.length || watchKeys.length || tierKeys.length ? (
              <details class="more-filters" ref={filtersRef} open={openPanel === "filters"}>
                <summary class="btn" aria-expanded={openPanel === "filters"} onClick={(e) => { e.preventDefault(); setOpenPanel((p) => (p === "filters" ? null : "filters")); }}>更多筛选</summary>
                <div class="panel card" onClick={(e) => { if ((e.target as HTMLElement).closest("a")) setOpenPanel(null); }}>
                  {issueKeys.length ? (
                    <><h3>标记</h3><div class="chips">{issueKeys.map((i) => <a key={i} class={`chip chip-small ${UPGRADE_ISSUES.includes(i) ? "chip-upgrade" : "chip-issue"}`} aria-current={status === `issue:${i}` ? "true" : undefined} href={href("/films", { ...params, status: `issue:${i}`, page: null })}>{ISSUE_LABELS[i]} <span class="count">{counts[`issue:${i}`]}</span></a>)}</div></>
                  ) : null}
                  {watchKeys.length ? (
                    <><h3>观看</h3><div class="chips">{watchKeys.map((k) => <a key={k} class="chip chip-small" aria-current={status === k ? "true" : undefined} href={href("/films", { ...params, status: k, page: null })}>{k === "watch:unwatched" ? "未看" : "已看"} <span class="count">{counts[k]}</span></a>)}</div></>
                  ) : null}
                  {tierKeys.length ? (
                    <><h3>画质</h3><div class="chips">{tierKeys.map((t) => <a key={t} class="chip chip-small" aria-current={status === `tier:${t}` ? "true" : undefined} href={href("/films", { ...params, status: `tier:${t}`, page: null })}>{t === "unknown" ? "未知" : `${t}p`} <span class="count">{counts[`tier:${t}`]}</span></a>)}</div></>
                  ) : null}
                </div>
              </details>
            ) : null}
          </div>
        ) : <span class="grow" />}
        <input class="films-search" type="search" aria-label="查找影片" value={draft} placeholder="查找片名、年份或 IMDb" onInput={(e) => onSearchInput((e.target as HTMLInputElement).value)} />
        <details class="range-search" ref={rangeRef} open={openPanel === "range"}>
          <summary class="btn" aria-expanded={openPanel === "range"} onClick={(e) => { e.preventDefault(); setOpenPanel((p) => (p === "range" ? null : "range")); }}>按序号寻片</summary>
          <form class="range-form card" onSubmit={runRange}>
            <div class="toolbar toolbar-flush">
              <label class="field"><span>从</span><input type="number" min={1} value={range.start} onInput={(e) => setRange({ ...range, start: (e.target as HTMLInputElement).value })} style={{ width: "96px" }} /></label>
              <label class="field"><span>到</span><input type="number" min={1} value={range.end} placeholder={range.start} onInput={(e) => setRange({ ...range, end: (e.target as HTMLInputElement).value })} style={{ width: "96px" }} /></label>
              <button class="btn btn-primary" type="submit" disabled={busy || !playlistId || !range.start}>寻片</button>
            </div>
          </form>
        </details>
        <div class="segmented" role="group" aria-label="显示方式">
          <button type="button" aria-pressed={view === "grid"} onClick={() => navigate(listHref({ view: null }), true)}>海报</button>
          <button type="button" aria-pressed={view === "list"} onClick={() => navigate(listHref({ view: "list" }), true)}>列表</button>
        </div>
      </div>
      {films.error && !data ? <ErrorNotice message={`片单读取失败：${films.error.message}`} onRetry={() => void films.reload()} /> : null}
      {!data && !films.error ? <><p class="visually-hidden">正在读取片单……</p><PosterSkeletons count={24} /></> : null}
      {data && !data.items.length ? (
        <EmptyState title={query ? "没有匹配的影片" : data.playlists.length ? "这个筛选下没有影片" : "还没有片单"}
          description={query ? "换个搜索词，或清空后查看全部。" : data.playlists.length ? "换个筛选条件，或回到全部。" : "导入一份片单，AutoList 会对照 Emby 找出还缺哪些。"}>
          {query || data.playlists.length
            ? <a class="btn btn-primary" href={href("/films", { ...params, status: null, q: null, page: null })}>查看全部</a>
            : <button class="btn btn-primary" type="button" onClick={() => setImporting(true)}>导入片单</button>}
        </EmptyState>
      ) : null}
      {data && upgradeMode && data.items.length ? (
        <div class="upgrade-bar" role="group" aria-label="批量升级">
          <span class="muted">画质低于 2160p 的已入馆影片 · 最多选 {UPGRADE_BATCH_MAX} 部</span>
          <span class="actions">
            <button class="btn btn-small" type="button" disabled={busy} onClick={() => setPicked(pageIds.slice(0, UPGRADE_BATCH_MAX))}>选前 {Math.min(UPGRADE_BATCH_MAX, pageIds.length)} 部</button>
            <button class="btn btn-small" type="button" disabled={busy || !selected.length} onClick={() => setPicked([])}>清除</button>
            <button class="btn btn-small btn-primary" type="button" disabled={busy || !selected.length} onClick={() => void run(
              () => api<FilmsUpgradeStarted>("/api/films/upgrade-search", { method: "POST", body: { ids: selected }, timeoutMs: 60000 }),
              (r) => `已开始为 ${r.started} 部影片找更高画质${r.skipped.length ? `，跳过 ${r.skipped.length} 部（${r.skipped[0].reason}）` : ""}`,
              async () => { setPicked([]); await films.reload(); },
            )}>找更高画质{selected.length ? `（${selected.length}）` : ""}</button>
          </span>
        </div>
      ) : null}
      {data && data.items.length && view === "grid" ? (
        <div class="film-wall">
          {data.items.map((f) => (
            <div key={f.id} class={upgradeMode ? "film-pick" : "film-pick-plain"}>
              {upgradeMode ? <input type="checkbox" class="film-pick-box" checked={selected.includes(f.id)} aria-label={`选择 ${f.title}`} onChange={() => togglePick(f.id)} /> : null}
              <button type="button" class="film-card" data-film={f.id} aria-current={route.filmId === f.id ? "true" : undefined}
                aria-label={`${f.title}，${f.status_label}${f.issue_labels.length ? `，${f.issue_labels.join("，")}` : ""}`} onClick={() => openFilm(f.id)}>
                <Poster id={f.id} title={f.title} rank={f.rank_no} url={f.poster_url} status={f.status} issues={f.issues} />
                <span class="shelf-rail" aria-hidden="true" />
                <span class="film-card-title">{f.title}</span>
                <span class="film-card-sub num">{f.year ?? "—"}</span>
              </button>
            </div>
          ))}
        </div>
      ) : null}
      {data && data.items.length && view === "list" ? (
        <table class="film-table">
          <thead><tr>{upgradeMode ? <th scope="col"><span class="visually-hidden">选择</span></th> : null}<th scope="col">序号</th><th scope="col">影片</th><th scope="col">年份</th><th scope="col" class="col-optional">IMDb</th><th scope="col">{upgradeMode ? "现有画质" : "状态"}</th></tr></thead>
          <tbody>
            {data.items.map((f) => (
              <tr key={f.id} onClick={() => openFilm(f.id)}>
                {upgradeMode ? <td onClick={(e) => e.stopPropagation()}><input type="checkbox" checked={selected.includes(f.id)} aria-label={`选择 ${f.title}`} onChange={() => togglePick(f.id)} /></td> : null}
                <td class="mono">{f.rank_no ?? "—"}</td>
                <td class="title-cell"><a href={href(`/films/${f.id}`, { ...params, page: page > 1 ? page : null })} onClick={(e) => e.stopPropagation()} style={{ color: "inherit", textDecoration: "none" }}><strong>{f.title}</strong></a><span>{f.original_title}</span></td>
                <td class="num">{f.year ?? "—"}</td>
                <td class="mono col-optional">{f.imdb_id ?? "—"}</td>
                <td>{upgradeMode ? <span class="mono">{f.library_tier ? `${f.library_tier}p` : "—"}</span> : <span style={{ display: "inline-flex", gap: "6px", flexWrap: "wrap" }}><StatusBadge status={f.status} /><IssueBadges issues={f.issues} /></span>}</td>
              </tr>
            ))}
          </tbody>
        </table>
      ) : null}
      {data && data.pages > 1 ? (
        <nav class="pager" aria-label="分页">
          <span class="muted">第 {data.page} / {data.pages} 页 · 共 {data.total} 部</span>
          <span class="actions">
            <a class="btn" aria-disabled={data.page <= 1} href={data.page > 1 ? listHref({ page: data.page - 1 }) : undefined}>上一页</a>
            <a class="btn" aria-disabled={data.page >= data.pages} href={data.page < data.pages ? listHref({ page: data.page + 1 }) : undefined}>下一页</a>
          </span>
        </nav>
      ) : null}
      {importing ? (
        <ImportDialog onClose={() => setImporting(false)} onImported={(r) => {
          toast.show(r.recognition_task_id ? `已导入 ${r.count} 部，开始识别 TMDB` : `已导入 ${r.count} 部${r.recognition_note ? `：${r.recognition_note}` : ""}`);
          navigate(href("/films", { playlist: r.id }));
        }} />
      ) : null}
      {route.filmId !== null ? <FilmDrawer key={route.filmId} id={route.filmId} onClose={() => navigate(listHref({}))} onChanged={() => void films.reload()} /> : null}
    </main>
  );
}
