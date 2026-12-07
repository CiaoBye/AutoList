import { useEffect, useRef, useState } from "preact/hooks";
import { api } from "../api";
import { confirmDialog } from "../components/ConfirmDialog";
import { ImportDialog } from "../components/ImportDialog";
import { Poster } from "../components/Poster";
import { SetupGuide } from "../components/SetupGuide";
import { HomeSkeleton } from "../components/Skeleton";
import { ErrorNotice } from "../components/StateViews";
import { SyncButton } from "../components/SyncButton";
import { forgetCurrentPlaylist, readCurrentPlaylist, rememberCurrentPlaylist } from "../currentPlaylist";
import { formatSize, percent } from "../format";
import { storageGet, storageSet, useAction, useLoad, useToast } from "../hooks";
import { href, navigate } from "../router";
import { STATUS_LABELS } from "../status";
import type { ActiveTask, Film, FilmStatus, HomeData, LibraryOverview, SearchTaskStarted, Todo } from "../types";

const BAR_ORDER: FilmStatus[] = ["in_library", "downloading", "selected", "candidates", "searching", "missing", "unchecked", "unrecognized"];
const TASK_LABELS: Record<ActiveTask["kind"], string> = { search: "寻片", recognition: "TMDB 识别", library: "刷新 Emby 状态", automation: "片单自动补全" };
const BATCH_SIZE = 50;
const SHELF_SIZE = 10;
const TODO_VISIBLE = 3;
const SNOOZE_KEY = "autolist.home.todo-snooze";
const SNOOZE_MS = 14 * 86400000;
const TIER_ORDER = ["2160", "1080", "720", "480", "unknown"] as const;

type DecisionTodo = Todo & { key: Exclude<Todo["key"], "search_missing"> };
type TodoView = { title: string; color: string; action: { label: string; href?: string; run?: () => Promise<unknown> } };
type Snooze = Record<string, { count: number; until: number }>;

const readSnooze = (): Snooze => { try { const v = JSON.parse(storageGet(SNOOZE_KEY) || "{}"); return v && typeof v === "object" ? v : {}; } catch { return {}; } };

export function startBatchSearch(playlistId: number): Promise<{ total: number }> {
  return api<SearchTaskStarted>("/api/search-tasks", { method: "POST", body: { playlist_id: playlistId, scope: "pending", count: BATCH_SIZE } });
}

const CountUp = ({ value }: { value: number }) => (
  <span class="score-num num count-up" style={{ "--n": value }}><span class="visually-hidden">{value}</span></span>
);

export function Home({ playlistParam: routePlaylist }: { playlistParam: string | null }) {
  const toast = useToast();
  const { busy, run } = useAction();
  const playlistParam = routePlaylist ?? readCurrentPlaylist();
  const [importing, setImporting] = useState(false);
  const [todosExpanded, setTodosExpanded] = useState(false);
  const [snooze, setSnooze] = useState<Snooze>(readSnooze);
  const home = useLoad<HomeData>(
    (signal) => api<HomeData>(`/api/home${playlistParam ? `?playlist_id=${encodeURIComponent(playlistParam)}` : ""}`, { signal }),
    [playlistParam],
    (d) => (d?.tasks.length ? 4000 : 60000),
    `home:${playlistParam ?? ""}`,
  );
  const importDialog = importing ? (
    <ImportDialog onClose={() => setImporting(false)} onImported={(r) => {
      toast.show(r.recognition_task_id ? `已导入 ${r.count} 部，开始识别 TMDB` : `已导入 ${r.count} 部${r.recognition_note ? `：${r.recognition_note}` : ""}`);
      navigate(href("/", { playlist: r.id })); void home.reload();
    }} />
  ) : null;

  const data = home.data;
  useEffect(() => { if (!routePlaylist && home.error?.status === 404 && readCurrentPlaylist()) { forgetCurrentPlaylist(); void home.reload(); } }, [home.error]);
  const lastRefresh = useRef(Date.now());
  useEffect(() => {
    const refresh = () => { if (document.visibilityState === "visible" && Date.now() - lastRefresh.current >= 2000) { lastRefresh.current = Date.now(); void home.reload(); } };
    document.addEventListener("visibilitychange", refresh); window.addEventListener("focus", refresh);
    return () => { document.removeEventListener("visibilitychange", refresh); window.removeEventListener("focus", refresh); };
  }, []);

  const hasNext = Boolean(data?.up_next.length);
  const tonight = useLoad<Film[]>((signal) => (data?.playlist_id == null ? Promise.resolve([]) : api<Film[]>(`/api/tonight?playlist_id=${data.playlist_id}&n=${SHELF_SIZE}`, { signal })), [data?.playlist_id]);
  const tonightFilms = hasNext ? [] : tonight.data ?? [];
  const homeReady = data !== null;
  const overview = useLoad<LibraryOverview | null>(
    (signal) => (homeReady ? api<LibraryOverview>(`/api/library/overview${data?.playlist_id == null ? "" : `?playlist_id=${data.playlist_id}`}`, { signal }) : Promise.resolve(null)),
    [homeReady, data?.playlist_id],
  );

  if (home.error && !data) return <main class="page"><ErrorNotice message={`首页数据读取失败：${home.error.message}`} onRetry={() => void home.reload()} /></main>;
  if (!data) return <main class="page page-home" aria-busy="true"><p class="visually-hidden">正在读取馆藏……</p><HomeSkeleton /></main>;
  if (!data.playlists.length || data.playlist_id === null) return <main class="page"><SetupGuide onImport={() => setImporting(true)} />{importDialog}</main>;

  const playlistId = data.playlist_id;
  const playlist = data.playlists.find((p) => p.id === playlistId);
  const { counts } = data;
  const missingTodo = data.todos.find((t) => t.key === "search_missing");
  const searching = data.tasks.some((t) => t.kind === "search");
  const remaining = counts.all - counts.in_library;
  const post = (path: string, msg: string) => () => run(() => api(path, { method: "POST" }), msg, () => home.reload());

  const describe = (todo: DecisionTodo): TodoView => {
    const films = (s: string) => href("/films", { playlist: playlistId, status: s });
    const pick = (s: string) => href("/pick", { status: s, playlist: playlistId });
    const siteList = `${(todo.names || []).join("、")}${todo.count > (todo.names?.length || 0) ? " 等" : ""}`;
    switch (todo.key) {
      case "pick": return { title: `${todo.count} 部有候选等待挑选`, color: "var(--st-candidates-fg)", action: { label: "去挑选", href: pick("candidates") } };
      case "submit": return { title: `${todo.count} 部已选定，尚未提交`, color: "var(--st-selected-fg)", action: { label: "去提交", href: pick("selected") } };
      case "unrecognized": return { title: `${todo.count} 部影片没能对上 TMDB`, color: "var(--st-unrecognized-fg)", action: { label: "查看", href: films("unrecognized") } };
      case "unchecked": return todo.emby_configured
        ? { title: `${todo.count} 部还没确认是否已在 Emby`, color: "var(--muted)", action: { label: "刷新 Emby 状态", run: post(`/api/playlists/${playlistId}/library-scan`, "已开始刷新 Emby 状态") } }
        : { title: `${todo.count} 部无法确认是否已入库`, color: "var(--muted)", action: { label: "去配置", href: href("/settings/services") } };
      case "no_eligible": return { title: `${todo.count} 部在等待资源`, color: "var(--muted)", action: { label: "查看", href: pick("no_eligible") } };
      case "submit_failed": return { title: `${todo.count} 部提交失败`, color: "var(--issue-fg)", action: { label: "查看", href: films("issue:submit_failed") } };
      case "context_expired": return { title: `${todo.count} 部候选已过期`, color: "var(--issue-fg)", action: { label: "查看", href: films("issue:context_expired") } };
      case "download_stalled": return { title: `${todo.count} 部下载停滞`, color: "var(--st-candidates-fg)", action: { label: "去换资源", href: pick("stalled") } };
      case "organize_failed": return { title: `${todo.count} 部整理失败`, color: "var(--issue-fg)", action: { label: "查看", href: films("issue:organize_failed") } };
      case "empty_sites": return { title: `${siteList} 搜不到结果`, color: "var(--st-candidates-fg)", action: { label: "查看站点", href: href("/settings/sites") } };
      case "paused_sites": return { title: `${siteList} 连续失败，已暂停搜索`, color: "var(--issue-fg)", action: { label: "查看站点", href: href("/settings/sites") } };
      case "failing_sites": return { title: `${siteList} 连接失败`, color: "var(--issue-fg)", action: { label: "查看站点", href: href("/settings/sites") } };
    }
  };

  const segments = BAR_ORDER.filter((s) => counts[s] > 0);
  const allDecisions = data.todos.filter((t): t is DecisionTodo => t.key !== "search_missing");
  const isSnoozed = (t: DecisionTodo) => { const e = snooze[`${playlistId}:${t.key}`]; return Boolean(e) && Date.now() < e.until && t.count <= e.count; };
  const snoozeTodo = (t: DecisionTodo) => { const next = { ...snooze, [`${playlistId}:${t.key}`]: { count: t.count, until: Date.now() + SNOOZE_MS } }; setSnooze(next); storageSet(SNOOZE_KEY, JSON.stringify(next)); };
  const decisions = allDecisions.filter((t) => !isSnoozed(t));
  const shownTodos = todosExpanded ? decisions : decisions.slice(0, TODO_VISIBLE);

  return (
    <main class="page page-home">
      <h1 class="visually-hidden">藏馆</h1>
      <div class={`home-top${decisions.length ? "" : " is-solo"}`}>
        <section class="card hero" aria-label="馆藏进度">
          <div class="hero-head">
            {data.playlists.length > 1 ? (
              <select class="hero-playlist" aria-label="片单" value={String(playlistId)} onChange={(e) => { const v = (e.target as HTMLSelectElement).value; rememberCurrentPlaylist(v); window.location.hash = href("/", { playlist: v }); }}>
                {data.playlists.map((p) => <option key={p.id} value={String(p.id)}>{p.name} · {p.item_count} 部</option>)}
              </select>
            ) : <span class="hero-title">{playlist?.name}</span>}
            <div class="actions">
              <a class="btn" href={href("/films", { playlist: playlistId })}>查看片单</a>
              <SyncButton onDone={() => home.reload()} />
              {missingTodo ? (
                <button class="btn btn-primary" type="button" disabled={busy || searching}
                  title={missingTodo.count > BATCH_SIZE ? `共 ${missingTodo.count} 部待寻片，按片单顺序每批 ${BATCH_SIZE} 部；完成后结果进入挑选` : "按片单顺序寻片，完成后结果进入挑选"}
                  onClick={() => void run(() => startBatchSearch(playlistId), (r) => `已开始为 ${r.total} 部缺片寻片`, () => home.reload())}>
                  {searching ? "寻片进行中" : busy ? "正在创建…" : `开始寻片 · ${Math.min(missingTodo.count, BATCH_SIZE)} 部`}
                </button>
              ) : null}
            </div>
          </div>
          <div class="hero-body">
            <div class="hero-main">
              <CountUp value={counts.in_library} />
              <span class="score-label">已入馆</span>
              <span class="score-sub">{remaining > 0 ? `共 ${counts.all} 部 · 还差 ${remaining} 部` : `共 ${counts.all} 部 · 已全部入馆`}{playlist && playlist.watched_count > 0 ? ` · 已看 ${playlist.watched_count} 部` : ""}</span>
            </div>
            <dl class="hero-stats">
              {segments.filter((s) => s !== "in_library").map((s) => <div key={s} data-status={s}><dt>{STATUS_LABELS[s]}</dt><dd class="num">{counts[s]}</dd></div>)}
            </dl>
          </div>
          <div class="meter">
            <div class="stack-bar" role="img" aria-label={segments.map((s) => `${STATUS_LABELS[s]} ${counts[s]} 部`).join("，")}>
              {segments.map((s) => <span key={s} data-status={s} style={{ width: `${percent(counts[s], counts.all)}%` }} />)}
            </div>
            <div class="meter-legend">
              {segments.map((s) => <a key={s} href={href("/films", { playlist: playlistId, status: s })}><i data-status={s} aria-hidden="true" />{STATUS_LABELS[s]} <span class="num">{counts[s]}</span></a>)}
            </div>
          </div>
          {overview.data && overview.data.in_library > 0 ? <Structure overview={overview.data} playlistId={playlistId} /> : null}
        </section>

        {decisions.length ? (
          <section class="card todo-card" aria-labelledby="todo-title">
            <div class="todo-head">
              <h2 id="todo-title" class="section-title">需要你决定</h2>
              {decisions.length > TODO_VISIBLE ? <button class="btn btn-small" type="button" onClick={() => setTodosExpanded(!todosExpanded)}>{todosExpanded ? "收起" : `还有 ${decisions.length - TODO_VISIBLE} 项`}</button> : null}
            </div>
            <ul class="todo-list">
              {shownTodos.map((todo) => {
                const v = describe(todo);
                return (
                  <li key={todo.key} class="todo">
                    <span class="dot" style={{ color: v.color }} aria-hidden="true" />
                    <span class="todo-text"><strong>{v.title}</strong></span>
                    {v.action.run
                      ? <button class="btn btn-small" type="button" disabled={busy} onClick={() => void v.action.run?.()}>{v.action.label}</button>
                      : <a class="btn btn-small" href={v.action.href}>{v.action.label}</a>}
                    <button class="btn btn-small" type="button" title="先不显示；数量增加或 14 天后再提醒" onClick={() => snoozeTodo(todo)}>忽略</button>
                  </li>
                );
              })}
            </ul>
          </section>
        ) : null}
      </div>

      {data.tasks.length ? (
        <section class="tasks" aria-labelledby="tasks-title">
          <h2 id="tasks-title" class="section-title">进行中</h2>
          {data.tasks.map((task) => (
            <div key={`${task.kind}-${task.id}`} class="card task">
              <span><strong>{TASK_LABELS[task.kind]}</strong><span class="muted"> · {task.playlist_name}</span></span>
              <span class="task-bar" role="progressbar" aria-valuemin={0} aria-valuemax={task.total || 0} aria-valuenow={task.completed || 0} aria-label={`${TASK_LABELS[task.kind]}进度`}>
                <span style={{ width: `${percent(task.completed, task.total)}%` }} />
              </span>
              <span class="task-tail">
                <span class="num muted">{task.status === "queued" ? "排队中" : `${task.completed} / ${task.total}`}</span>
                {task.kind === "search" ? (
                  <>
                    <a class="btn btn-small" href={href("/timeline", { task: task.id })}>详情</a>
                    <button class="btn btn-small" type="button" disabled={busy} onClick={async () => {
                      if (!(await confirmDialog({ title: "取消这个寻片任务？", message: "已找到的候选会保留。", confirmText: "取消任务", danger: true }))) return;
                      void post(`/api/search-tasks/${task.id}/cancel`, "寻片任务已取消")();
                    }}>取消</button>
                  </>
                ) : null}
              </span>
            </div>
          ))}
        </section>
      ) : null}

      {data.up_next.length ? <Shelf title="接下来寻片" id="next-title" films={data.up_next} playlistId={playlistId} ranked link={{ label: `全部缺片 ${missingTodo?.count ?? data.up_next.length} 部`, href: href("/films", { playlist: playlistId, status: "missing" }) }} /> : null}
      {tonightFilms.length ? <Shelf title="今晚看什么" id="tonight-title" films={tonightFilms} playlistId={playlistId} action={{ label: "换一批", onClick: () => void tonight.reload() }} link={playlist && playlist.watched_count > 0 ? { label: "全部未看", href: href("/films", { playlist: playlistId, status: "watch:unwatched" }) } : undefined} /> : null}
      {data.recent.length ? <Shelf title="最近入馆" id="shelf-title" films={data.recent} playlistId={playlistId} link={{ label: `查看全部 ${counts.in_library} 部`, href: href("/films", { playlist: playlistId, status: "in_library" }) }} /> : null}
      {importDialog}
    </main>
  );
}

function Structure({ overview, playlistId }: { overview: LibraryOverview; playlistId: number }) {
  const total = overview.in_library;
  const shown = TIER_ORDER.filter((t) => (overview.tiers[t] ?? 0) > 0);
  return (
    <p class="hero-meta" aria-label="馆藏结构">
      画质{" "}
      {shown.map((t, i) => (
        <span key={t}>{i ? " · " : ""}<a href={href("/films", { playlist: playlistId, status: `tier:${t}` })}>{t === "unknown" ? "未知" : `${t}p`} <span class="num">{overview.tiers[t]}</span></a></span>
      ))}
      {overview.duplicates > 0 ? <span>{" · "}<a href={href("/films", { playlist: playlistId, status: "issue:duplicate" })}>重复版本 <span class="num">{overview.duplicates}</span></a></span> : null}
      {overview.sized > 0 ? <span title={overview.sized < total ? `已记录 ${overview.sized} / ${total} 部的体积，刷新 Emby 状态后更完整` : undefined}>{" · "}占用 {formatSize(overview.total_size)}{overview.sized < total ? "+" : ""}</span> : null}
    </p>
  );
}

function Shelf({ title, id, films, playlistId, link, action, ranked = false }: {
  title: string; id: string; films: Film[]; playlistId: number; link?: { label: string; href: string }; action?: { label: string; onClick: () => void }; ranked?: boolean;
}) {
  return (
    <section class="shelf" aria-labelledby={id}>
      <div class="shelf-head">
        <h2 id={id} class="section-title">{title}</h2>
        <span class="shelf-head-links">
          {action ? <button class="btn btn-small" type="button" onClick={action.onClick}>{action.label}</button> : null}
          {link ? <a href={link.href}>{link.label}</a> : null}
        </span>
      </div>
      <div class="shelf-row">
        {films.slice(0, SHELF_SIZE).map((film) => (
          <a key={film.id} class="film-card" data-film={film.id} href={href(`/films/${film.id}`, { playlist: playlistId })}
            aria-label={`${film.title}，${film.status_label}${film.issue_labels.length ? `，${film.issue_labels.join("，")}` : ""}`}>
            <Poster id={film.id} title={film.title} rank={ranked ? film.rank_no : null} url={film.poster_url} status={film.status} issues={film.issues} />
            <span class="shelf-rail" aria-hidden="true" />
            <span class="film-card-title" title={film.title}>{film.title}</span>
            <span class="film-card-sub num">{film.year ?? "—"}</span>
          </a>
        ))}
      </div>
    </section>
  );
}
