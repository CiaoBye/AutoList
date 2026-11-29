import { useEffect, useRef, useState } from "preact/hooks";
import { api, ApiError } from "../api";
import { SetupGuide } from "../components/SetupGuide";
import { ImportDialog } from "../components/ImportDialog";
import { Poster } from "../components/Poster";
import { SyncButton } from "../components/SyncButton";
import { HomeSkeleton } from "../components/Skeleton";
import { formatSize, percent, percentLabel } from "../format";
import { useFitCount, useLoad, useShelfCardWidth, useToast } from "../hooks";
import { href, navigate } from "../router";
import { STATUS_LABELS } from "../status";
import type { ActiveTask, Film, FilmStatus, HomeData, LibraryOverview, SearchTaskStarted, Todo } from "../types";
import { forgetCurrentPlaylist, readCurrentPlaylist, rememberCurrentPlaylist } from "../currentPlaylist";
import { confirmDialog } from "../components/ConfirmDialog";

const BAR_ORDER: FilmStatus[] = [
  "in_library",
  "downloading",
  "selected",
  "candidates",
  "searching",
  "missing",
  "unchecked",
  "unrecognized",
];

const TASK_LABELS: Record<ActiveTask["kind"], string> = {
  search: "寻片",
  recognition: "TMDB 识别",
  library: "刷新 Emby 状态",
  automation: "片单自动补全",
};

const BATCH_SIZE = 50;
/** 待决定事项默认最多显示几条，其余折叠，避免挤掉下方海报。 */
const TODO_VISIBLE = 3;

/** “寻片”已由进度卡的主按钮承担，右侧只列需要人工判断的事项。 */
type DecisionTodo = Todo & { key: Exclude<Todo["key"], "search_missing"> };

interface TodoView {
  title: string;
  color: string;
  action: { label: string; href?: string; run?: () => Promise<void> };
}

/** “需要你决定”里暂时不想看的事项：忽略后先不显示，数量增加或过了 14 天再提醒（只记在这个浏览器里）。 */
const SNOOZE_KEY = "autolist.home.todo-snooze";
const SNOOZE_MS = 14 * 86400000;
type Snooze = Record<string, { count: number; until: number }>;

const readSnooze = (): Snooze => {
  try {
    const value = JSON.parse(localStorage.getItem(SNOOZE_KEY) || "{}");
    return value && typeof value === "object" ? (value as Snooze) : {};
  } catch {
    return {};
  }
};

const writeSnooze = (value: Snooze): void => {
  try {
    localStorage.setItem(SNOOZE_KEY, JSON.stringify(value));
  } catch {
    // 记不住也没关系，只是刷新后会再显示。
  }
};

export function startBatchSearch(playlistId: number): Promise<{ total: number }> {
  return api<SearchTaskStarted>("/api/search-tasks", {
    method: "POST",
    body: { playlist_id: playlistId, scope: "pending", count: BATCH_SIZE },
  });
}

/** 统计数字：真实数字留给读屏，屏幕上由 CSS 计数器显示，进场时从 0 滚到目标值（motion.css）。 */
function CountUp({ value }: { value: number }) {
  return (
    <span class="score-num num count-up" style={{ "--n": value }}>
      <span class="visually-hidden">{value}</span>
    </span>
  );
}

export function Home({ playlistParam: routePlaylist }: { playlistParam: string | null }) {
  const toast = useToast();
  // 不带 playlist 时显示当前片单（首页或片单页最后选的）。
  const playlistParam = routePlaylist ?? readCurrentPlaylist();
  const [busy, setBusy] = useState(false);
  const [importing, setImporting] = useState(false);
  const [todosExpanded, setTodosExpanded] = useState(false);
  const [snooze, setSnooze] = useState<Snooze>(readSnooze);
  const home = useLoad<HomeData>(
    (signal) => api<HomeData>(`/api/home${playlistParam ? `?playlist_id=${encodeURIComponent(playlistParam)}` : ""}`, { signal }),
    [playlistParam],
    (data) => (data?.tasks.length ? 4000 : 60000),
    `home:${playlistParam ?? ""}`,
  );

  const importDialog = importing ? (
    <ImportDialog
      onClose={() => setImporting(false)}
      onImported={(result) => {
        toast.show(result.recognition_task_id ? `已导入 ${result.count} 部，开始识别 TMDB` : `已导入 ${result.count} 部${result.recognition_note ? `：${result.recognition_note}` : ""}`);
        navigate(href("/", { playlist: result.id }));
        void home.reload();
      }}
    />
  ) : null;

  const data = home.data;
  useEffect(() => {
    if (!routePlaylist && home.error?.status === 404 && readCurrentPlaylist()) {
      forgetCurrentPlaylist();
      void home.reload();
    }
  }, [home.error]);
  // 切回本页时立即刷新，待办不滞后于在别处所做的操作（如手动下载、站点验证）。
  // 打开页面时 focus 与 visibilitychange 也会触发：两秒内已读过就不再重复请求。
  const lastRefresh = useRef(Date.now());
  useEffect(() => {
    const refresh = () => {
      if (document.visibilityState !== "visible" || Date.now() - lastRefresh.current < 2000) return;
      lastRefresh.current = Date.now();
      void home.reload();
    };
    document.addEventListener("visibilitychange", refresh);
    window.addEventListener("focus", refresh);
    return () => {
      document.removeEventListener("visibilitychange", refresh);
      window.removeEventListener("focus", refresh);
    };
  }, []);
  // 两排海报（接下来寻片、最近入馆）按窗口剩余高度定尺寸；任务、待办变化会改变海报架的位置。
  // 版式固定为两排海报：有“接下来寻片”时各占一排，没有时“最近入馆”独占两排，铺满首屏。
  const hasNext = Boolean(data?.up_next.length);
  // 没有缺片要寻时，第二排给“今晚看什么”（已入馆、Emby 里还没看过的随机几部）。
  const tonight = useLoad<Film[]>(
    (signal) => (data?.playlist_id == null ? Promise.resolve([]) : api<Film[]>(`/api/tonight?playlist_id=${data.playlist_id}&n=12`, { signal })),
    [data?.playlist_id],
  );
  const tonightFilms = hasNext ? [] : tonight.data ?? [];
  // 等首页数据到了、知道是哪份片单再读，免得先按“全部片单”读一次再按片单读一次。
  const homeReady = data !== null;
  const overview = useLoad<LibraryOverview | null>(
    (signal) =>
      homeReady
        ? api<LibraryOverview>(`/api/library/overview${data?.playlist_id == null ? "" : `?playlist_id=${data.playlist_id}`}`, { signal })
        : Promise.resolve(null),
    [homeReady, data?.playlist_id],
  );
  const recentLines = hasNext || tonightFilms.length ? 1 : 2;
  const shelfLines = [...(hasNext ? [1] : []), ...(tonightFilms.length ? [1] : []), ...(data?.recent.length ? [recentLines] : [])];
  const shelves = useShelfCardWidth(shelfLines, [data?.tasks.length, data?.todos.length, todosExpanded, Boolean(data), Boolean(overview.data?.in_library)]);
  if (home.error && !data) {
    return (
      <main class="page">
        <div class="notice notice-bad" role="alert">
          首页数据读取失败：{home.error.message}
          <button class="btn btn-small" type="button" onClick={() => void home.reload()}>
            重试
          </button>
        </div>
      </main>
    );
  }
  if (!data) {
    return (
      <main class="page page-home" aria-busy="true">
        <p class="visually-hidden">正在读取馆藏……</p>
        <HomeSkeleton />
      </main>
    );
  }
  if (!data.playlists.length || data.playlist_id === null) {
    return (
      <main class="page">
        <SetupGuide onImport={() => setImporting(true)} />
        {importDialog}
      </main>
    );
  }

  const playlistId = data.playlist_id;
  const playlist = data.playlists.find((item) => item.id === playlistId);
  const counts = data.counts;
  const missingTodo = data.todos.find((todo) => todo.key === "search_missing");
  const searching = data.tasks.some((task) => task.kind === "search");
  const remaining = counts.all - counts.in_library;

  const runBatch = async () => {
    setBusy(true);
    try {
      const result = await startBatchSearch(playlistId);
      toast.show(`已开始为 ${result.total} 部缺片寻片`);
      await home.reload();
    } catch (error) {
      toast.show(error instanceof ApiError ? error.message : "寻片任务创建失败");
    } finally {
      setBusy(false);
    }
  };

  const post = (path: string, success: string) => async () => {
    try {
      await api(path, { method: "POST" });
      toast.show(success);
      await home.reload();
    } catch (error) {
      toast.show(error instanceof ApiError ? error.message : "操作失败");
    }
  };

  const describe = (todo: DecisionTodo): TodoView => {
    const films = (status: string) => href("/films", { playlist: playlistId, status });
    switch (todo.key) {
      case "pick":
        return {
          title: `${todo.count} 部有候选等待挑选`,
          color: "var(--st-candidates-fg)",
          action: { label: "去挑选", href: href("/pick", { status: "candidates", playlist: playlistId }) },
        };
      case "submit":
        return {
          title: `${todo.count} 部已选定，尚未提交`,
          color: "var(--st-selected-fg)",
          action: { label: "去提交", href: href("/pick", { status: "selected", playlist: playlistId }) },
        };
      case "unrecognized":
        return {
          title: `${todo.count} 部影片没能对上 TMDB`,
          color: "var(--st-unrecognized-fg)",
          action: { label: "查看", href: films("unrecognized") },
        };
      case "unchecked":
        return todo.emby_configured
          ? {
              title: `${todo.count} 部还没确认是否已在 Emby`,
              color: "var(--muted)",
              action: { label: "刷新 Emby 状态", run: post(`/api/playlists/${playlistId}/library-scan`, "已开始刷新 Emby 状态") },
            }
          : {
              title: `${todo.count} 部无法确认是否已入库`,
              color: "var(--muted)",
              action: { label: "去配置", href: href("/settings/services") },
            };
      case "no_eligible":
        return {
          title: `${todo.count} 部在等待资源`,
          color: "var(--muted)",
          action: { label: "查看", href: href("/pick", { status: "no_eligible", playlist: playlistId }) },
        };
      case "submit_failed":
        return {
          title: `${todo.count} 部提交失败`,
          color: "var(--issue-fg)",
          action: { label: "查看", href: films("issue:submit_failed") },
        };
      case "context_expired":
        return {
          title: `${todo.count} 部候选已过期`,
          color: "var(--issue-fg)",
          action: { label: "查看", href: films("issue:context_expired") },
        };
      case "download_stalled":
        return {
          title: `${todo.count} 部下载停滞`,
          color: "var(--st-candidates-fg)",
          action: { label: "去换资源", href: href("/pick", { status: "stalled", playlist: playlistId }) },
        };
      case "organize_failed":
        return {
          title: `${todo.count} 部整理失败`,
          color: "var(--issue-fg)",
          action: { label: "查看", href: films("issue:organize_failed") },
        };
      case "empty_sites":
        return {
          title: `${(todo.names || []).join("、")}${todo.count > (todo.names?.length || 0) ? " 等" : ""} 搜不到结果`,
          color: "var(--st-candidates-fg)",
          action: { label: "查看站点", href: href("/settings/sites") },
        };
      case "paused_sites":
        return {
          title: `${(todo.names || []).join("、")}${todo.count > (todo.names?.length || 0) ? " 等" : ""} 连续失败，已暂停搜索`,
          color: "var(--issue-fg)",
          action: { label: "查看站点", href: href("/settings/sites") },
        };
      case "failing_sites":
        return {
          title: `${(todo.names || []).join("、")}${todo.count > (todo.names?.length || 0) ? " 等" : ""} 连接失败`,
          color: "var(--issue-fg)",
          action: { label: "查看站点", href: href("/settings/sites") },
        };
    }
  };

  const segments = BAR_ORDER.filter((status) => counts[status] > 0);
  const others = segments.filter((status) => status !== "in_library");

  const allDecisions = data.todos.filter((todo): todo is DecisionTodo => todo.key !== "search_missing");
  const snoozeId = (todo: DecisionTodo) => `${playlistId}:${todo.key}`;
  const isSnoozed = (todo: DecisionTodo) => {
    const entry = snooze[snoozeId(todo)];
    return Boolean(entry) && Date.now() < entry.until && todo.count <= entry.count;
  };
  const snoozeTodo = (todo: DecisionTodo) => {
    const next = { ...snooze, [snoozeId(todo)]: { count: todo.count, until: Date.now() + SNOOZE_MS } };
    setSnooze(next);
    writeSnooze(next);
  };
  const decisions = allDecisions.filter((todo) => !isSnoozed(todo));
  const shownTodos = todosExpanded ? decisions : decisions.slice(0, TODO_VISIBLE);

  return (
    <main class="page page-home">
      <h1 class="visually-hidden">藏馆</h1>
      <div class={`home-grid${decisions.length ? "" : " is-solo"}`}>
        <section class="card progress-card" aria-label="馆藏进度">
          <div class="progress-head">
            {data.playlists.length > 1 ? (
              <select
                class="progress-playlist"
                aria-label="片单"
                value={String(playlistId)}
                onChange={(event) => {
                  rememberCurrentPlaylist((event.target as HTMLSelectElement).value);
                  window.location.hash = href("/", { playlist: (event.target as HTMLSelectElement).value });
                }}
              >
                {data.playlists.map((item) => (
                  <option key={item.id} value={String(item.id)}>
                    {item.name} · {item.item_count} 部
                  </option>
                ))}
              </select>
            ) : (
              <span class="muted progress-playlist-name">{playlist?.name}</span>
            )}
            <div class="actions">
              <a class="btn" href={href("/films", { playlist: playlistId })}>
                查看片单
              </a>
              <SyncButton onDone={() => home.reload()} />
              {missingTodo ? (
                <button
                  class="btn btn-primary"
                  type="button"
                  disabled={busy || searching}
                  title={missingTodo.count > BATCH_SIZE
                    ? `共 ${missingTodo.count} 部待寻片，按片单顺序每批 ${BATCH_SIZE} 部；完成后结果进入挑选`
                    : "按片单顺序寻片，完成后结果进入挑选"}
                  onClick={() => void runBatch()}
                >
                  {searching ? "寻片进行中" : busy ? "正在创建…" : `开始寻片 · ${Math.min(missingTodo.count, BATCH_SIZE)} 部`}
                </button>
              ) : null}
            </div>
          </div>
          <div class="scoreboard">
            <div class="score score-main" data-status="in_library">
              <span class="score-label">已入馆</span>
              <CountUp value={counts.in_library} />
              <span class="score-sub">{remaining > 0 ? `共 ${counts.all} 部 · 还差 ${remaining} 部` : `共 ${counts.all} 部 · 已全部入馆`}{playlist && playlist.watched_count > 0 ? ` · 已看 ${playlist.watched_count} 部` : ""}</span>
            </div>
            {others.map((status) => (
              <div key={status} class="score" data-status={status}>
                <span class="score-label">{STATUS_LABELS[status]}</span>
                <CountUp value={counts[status]} />
                <span class="score-sub num">{percentLabel(counts[status], counts.all)}%</span>
              </div>
            ))}
          </div>
          <div
            class="stack-bar"
            role="img"
            aria-label={segments.map((status) => `${STATUS_LABELS[status]} ${counts[status]} 部`).join("，")}
          >
            {segments.map((status) => (
              <span key={status} data-status={status} style={{ width: `${percent(counts[status], counts.all)}%` }} />
            ))}
          </div>
          {overview.data && overview.data.in_library > 0 ? <Structure overview={overview.data} playlistId={playlistId} /> : null}
        </section>

        {decisions.length ? (
          <section class="card todo-card" aria-labelledby="todo-title">
            <div class="todo-head">
              <h2 id="todo-title" class="section-title">
                需要你决定
              </h2>
              {decisions.length > TODO_VISIBLE ? (
                <button class="btn btn-small" type="button" onClick={() => setTodosExpanded(!todosExpanded)}>
                  {todosExpanded ? "收起" : `还有 ${decisions.length - TODO_VISIBLE} 项`}
                </button>
              ) : null}
            </div>
            <ul class="todo-list">
                {shownTodos.map((todo) => {
                  const view = describe(todo);
                  return (
                    <li key={todo.key} class="todo">
                      <span class="dot" style={{ color: view.color }} aria-hidden="true" />
                      <span class="todo-text">
                        <strong>{view.title}</strong>
                      </span>
                      {view.action.run ? (
                        <button class="btn btn-small" type="button" disabled={busy} onClick={() => void view.action.run?.()}>
                          {view.action.label}
                        </button>
                      ) : (
                        <a class="btn btn-small" href={view.action.href}>
                          {view.action.label}
                        </a>
                      )}
                      <button class="btn btn-small" type="button" title="先不显示；数量增加或 14 天后再提醒" onClick={() => snoozeTodo(todo)}>
                        忽略
                      </button>
                    </li>
                  );
                })}
            </ul>
          </section>
        ) : null}
      </div>

      {data.tasks.length ? (
        <section class="tasks" aria-labelledby="tasks-title">
          <h2 id="tasks-title" class="section-title">
            进行中
          </h2>
          {data.tasks.map((task) => (
            <div key={`${task.kind}-${task.id}`} class="card task">
              <span>
                <strong>{TASK_LABELS[task.kind]}</strong>
                <span class="muted"> · {task.playlist_name}</span>
              </span>
              <span
                class="task-bar"
                role="progressbar"
                aria-valuemin={0}
                aria-valuemax={task.total || 0}
                aria-valuenow={task.completed || 0}
                aria-label={`${TASK_LABELS[task.kind]}进度`}
              >
                <span style={{ width: `${percent(task.completed, task.total)}%` }} />
              </span>
              <span class="task-tail">
                <span class="num muted">
                  {task.status === "queued" ? "排队中" : `${task.completed} / ${task.total}`}
                </span>
                {task.kind === "search" ? (
                  <>
                    <a class="btn btn-small" href={href("/timeline", { task: task.id })}>
                      详情
                    </a>
                    <button
                      class="btn btn-small"
                      type="button"
                      disabled={busy}
                      onClick={async () => {
                        if (!(await confirmDialog({ title: "取消这个寻片任务？", message: "已找到的候选会保留。", confirmText: "取消任务", danger: true }))) return;
                        void post(`/api/search-tasks/${task.id}/cancel`, "寻片任务已取消")();
                      }}
                    >
                      取消
                    </button>
                  </>
                ) : null}
              </span>
            </div>
          ))}
        </section>
      ) : null}

      <div ref={shelves.ref} class={`shelves${shelves.ready ? " is-ready" : ""}`}>
      {data.up_next.length
        ? (
            <Shelf
              cardWidth={shelves.width}
              title="接下来寻片"
              id="next-title"
              films={data.up_next}
              playlistId={playlistId}
              ranked
              link={{ label: `全部缺片 ${missingTodo?.count ?? data.up_next.length} 部`, href: href("/films", { playlist: playlistId, status: "missing" }) }}
            />
          )
        : null}
      {tonightFilms.length
        ? (
            <Shelf
              cardWidth={shelves.width}
              title="今晚看什么"
              id="tonight-title"
              films={tonightFilms}
              playlistId={playlistId}
              action={{ label: "换一批", onClick: () => void tonight.reload() }}
              link={playlist && playlist.watched_count > 0 ? { label: `全部未看`, href: href("/films", { playlist: playlistId, status: "watch:unwatched" }) } : undefined}
            />
          )
        : null}
      {data.recent.length
        ? (
            <Shelf
              cardWidth={shelves.width}
              title="最近入馆"
              id="shelf-title"
              films={data.recent}
              lines={recentLines}
              playlistId={playlistId}
              link={{ label: `查看全部 ${counts.in_library} 部`, href: href("/films", { playlist: playlistId, status: "in_library" }) }}
            />
          )
        : null}
      </div>
      {importDialog}
    </main>
  );
}

const TIER_ORDER = ["2160", "1080", "720", "480", "unknown"] as const;
const tierLabel = (tier: string): string => (tier === "unknown" ? "未知" : `${tier}p`);

/** 馆藏结构：已入馆影片的画质分布色带，加重复版本与占用空间；点图例直达书目对应筛选。 */
function Structure({ overview, playlistId }: { overview: LibraryOverview; playlistId: number }) {
  const total = overview.in_library;
  const shown = TIER_ORDER.filter((tier) => (overview.tiers[tier] ?? 0) > 0);
  return (
    <div class="structure" aria-label="馆藏结构">
      <div
        class="structure-bar"
        role="img"
        aria-label={shown.map((tier) => `${tierLabel(tier)} ${overview.tiers[tier]} 部`).join("，")}
      >
        {shown.map((tier) => (
          <span key={tier} data-tier={tier} style={{ width: `${percent(overview.tiers[tier], total)}%` }} title={`${tierLabel(tier)} ${overview.tiers[tier]} 部`} />
        ))}
      </div>
      <div class="structure-legend">
        {shown.map((tier) => (
          <a key={tier} href={href("/films", { playlist: playlistId, status: `tier:${tier}` })}>
            <i data-tier={tier} aria-hidden="true" />
            {tierLabel(tier)} <span class="num">{overview.tiers[tier]}</span>
          </a>
        ))}
        {overview.duplicates > 0 ? (
          <a href={href("/films", { playlist: playlistId, status: "issue:duplicate" })}>
            重复版本 <span class="num">{overview.duplicates}</span>
          </a>
        ) : null}
        {overview.sized > 0 ? (
          <span class="muted" title={overview.sized < total ? `已记录 ${overview.sized} / ${total} 部的体积，刷新 Emby 状态后更完整` : undefined}>
            占用 {formatSize(overview.total_size)}{overview.sized < total ? "+" : ""}
          </span>
        ) : null}
      </div>
    </div>
  );
}

/** 海报间距，需与 styles/home.css 中 .shelf-row 的间距一致。 */
const SHELF_GAP = 16;

interface ShelfProps {
  title: string;
  id: string;
  films: Film[];
  playlistId: number;
  link?: { label: string; href: string };
  /** 标题旁的小按钮（如“换一批”）。 */
  action?: { label: string; onClick: () => void };
  ranked?: boolean;
  cardWidth: number;
  /** 宽屏下显示几排海报。 */
  lines?: number;
}

/** 首页海报架：宽屏按可用宽度排满指定的排数，窄屏横向滑动显示全部。 */
function Shelf({ title, id, films, playlistId, link, action, ranked = false, cardWidth, lines = 1 }: ShelfProps) {
  const { ref, count } = useFitCount(cardWidth, SHELF_GAP);
  const shown = count === null ? films : films.slice(0, count * lines);
  return (
    <section class="shelf" aria-labelledby={id}>
      <div class="shelf-head">
        <h2 id={id} class="section-title">
          {title}
        </h2>
        <span class="shelf-head-links">
          {action ? <button class="btn btn-small" type="button" onClick={action.onClick}>{action.label}</button> : null}
          {link ? <a href={link.href}>{link.label}</a> : null}
        </span>
      </div>
      <div
        ref={ref}
        class="shelf-row"
        style={{ "--shelf-card": `${cardWidth}px`, ...(count === null ? {} : { gridTemplateColumns: `repeat(${count}, ${cardWidth}px)` }) }}
      >
        {shown.map((film) => (
          <a
            key={film.id}
            class="film-card"
            data-film={film.id}
            href={href(`/films/${film.id}`, { playlist: playlistId })}
            aria-label={`${film.title}，${film.status_label}${film.issue_labels.length ? `，${film.issue_labels.join("，")}` : ""}`}
          >
            <Poster
              id={film.id}
              title={film.title}
              rank={ranked ? film.rank_no : null}
              url={film.poster_url}
              status={film.status}
              issues={film.issues}
            />
            <span class="shelf-rail" aria-hidden="true" />
            <span class="film-card-title" title={film.title}>{film.title}</span>
            <span class="film-card-sub">
              {film.year ?? "—"} · {film.original_title}
            </span>
          </a>
        ))}
      </div>
    </section>
  );
}
