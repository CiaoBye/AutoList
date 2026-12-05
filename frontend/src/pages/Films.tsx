import { useEffect, useRef, useState } from "preact/hooks";
import { api, ApiError } from "../api";
import { ImportDialog } from "../components/ImportDialog";
import { Poster } from "../components/Poster";
import { PosterSkeletons } from "../components/Skeleton";
import { EmptyState, ErrorNotice } from "../components/StateViews";
import { IssueBadges, StatusBadge } from "../components/StatusBadge";
import { useLoad, useToast } from "../hooks";
import { href, navigate, type Route } from "../router";
import { ISSUE_LABELS, STATUS_LABELS, UPGRADE_ISSUES } from "../status";
import type { FilmIssue, FilmPage, FilmsUpgradeStarted, FilmStatus, SearchTaskStarted } from "../types";
import { FilmDrawer } from "./FilmDrawer";
import { startBatchSearch } from "./Home";
import { forgetCurrentPlaylist, readCurrentPlaylist, rememberCurrentPlaylist } from "../currentPlaylist";

const PAGE_SIZE = 120;
const ALWAYS_SHOWN: FilmStatus[] = ["missing", "in_library"];
const FILTER_ORDER: FilmStatus[] = [
  "missing",
  "candidates",
  "selected",
  "searching",
  "downloading",
  "in_library",
  "unrecognized",
  "unchecked",
];
const ISSUES: FilmIssue[] = [
  "no_eligible", "submit_failed", "context_expired", "download_stalled", "organize_failed", "upgrade_ready", "upgradable", "duplicate",
];
/** 一次批量升级最多选这么多部（站点请求照常经各站点的限速）。 */
const UPGRADE_BATCH_MAX = 20;
/** “更多筛选”里的画质档位（与馆藏结构的档位一致）。 */
const TIERS = ["2160", "1080", "720", "480", "unknown"] as const;

type View = "grid" | "list";

export function Films({ route }: { route: Route }) {
  const toast = useToast();
  // 不带 playlist 时显示当前片单（首页或片单页最后选的）；“全部片单”写作 playlist=all。
  const playlistParam = route.query.get("playlist");
  const showAll = playlistParam === "all";
  const playlist = showAll ? null : playlistParam ?? readCurrentPlaylist();
  const status = route.query.get("status") || "all";
  const query = route.query.get("q") || "";
  const page = Math.max(1, Number(route.query.get("page") || 1));
  const view: View = route.query.get("view") === "list" ? "list" : "grid";
  const [draft, setDraft] = useState(query);
  const [busy, setBusy] = useState(false);
  const [importing, setImporting] = useState(false);
  const [range, setRange] = useState({ start: "", end: "" });
  const [picked, setPicked] = useState<number[]>([]);
  const debounce = useRef<number | undefined>(undefined);

  const params = { playlist: showAll ? "all" : playlist, status: status === "all" ? null : status, q: query || null, view: view === "grid" ? null : view };
  const listHref = (overrides: Record<string, string | number | null>) => href("/films", { ...params, page: page > 1 ? page : null, ...overrides });

  const films = useLoad<FilmPage>(
    (signal) => {
      const search = new URLSearchParams({ status, page: String(page), page_size: String(PAGE_SIZE) });
      if (playlist) search.set("playlist_id", playlist);
      if (query) search.set("q", query);
      return api<FilmPage>(`/api/films?${search.toString()}`, { signal });
    },
    [playlist, status, query, page],
    (data) => (data && data.counts.searching > 0 ? 5000 : null),
    `films:${playlist}:${status}:${query}:${page}`,
  );

  useEffect(() => setDraft(query), [query]);

  // 离开本页时作废还没触发的搜索输入，免得它把刚完成的导航拉回来。
  // 页内的路由参数变了（切视图、换筛选）则不取消：延迟触发时读取最新的参数，输入框与地址里的搜索词才始终一致。
  const paramsRef = useRef(params);
  paramsRef.current = params;
  useEffect(() => () => window.clearTimeout(debounce.current), []);

  // 记住的片单已被删除：忘掉它，回到默认。
  useEffect(() => {
    if (!playlistParam && films.error?.status === 404 && readCurrentPlaylist()) {
      forgetCurrentPlaylist();
      navigate(href("/films", { ...params, playlist: null, page: null }), true);
    }
  }, [films.error]);

  // 第一次进入、还没有当前片单时，默认显示排在最前的片单。
  useEffect(() => {
    const first = films.data?.playlists[0]?.id;
    if (!showAll && !playlist && first) {
      rememberCurrentPlaylist(first);
      navigate(href("/films", { ...params, playlist: first, page: null }), true);
    }
  }, [films.data, showAll, playlist]);

  const onSearchInput = (value: string) => {
    setDraft(value);
    window.clearTimeout(debounce.current);
    debounce.current = window.setTimeout(() => {
      navigate(href("/films", { ...paramsRef.current, q: value.trim() || null, page: null }), true);
    }, 300);
  };

  const data = films.data;
  const playlistId = playlist ? Number(playlist) : data?.playlists[0]?.id ?? null;
  const counts = data?.counts;
  // 主行只留状态；标记、观看与画质收进“更多筛选”，正在用的那一项留在主行方便取消。
  const issueKeys = ISSUES.filter((issue) => (counts?.[`issue:${issue}`] ?? 0) > 0);
  // Emby 里一部都没看过时，“未看”就是全部已入馆、“已看”恒为 0，不显示这组筛选（正在用时仍显示，方便取消）。
  const watchKeys = (counts?.["watch:watched"] ?? 0) > 0 || status.startsWith("watch:") ? (["watch:unwatched", "watch:watched"] as const) : [];
  const tierKeys = TIERS.filter((tier) => (counts?.[`tier:${tier}`] ?? 0) > 0);
  const activeSecondary = (() => {
    if (!counts) return null;
    if (status.startsWith("issue:")) return { label: ISSUE_LABELS[status.slice(6) as FilmIssue] ?? "标记", count: counts[status] ?? 0 };
    if (status.startsWith("watch:")) return { label: status === "watch:watched" ? "已看" : "未看", count: counts[status] ?? 0 };
    if (status.startsWith("tier:")) return { label: status === "tier:unknown" ? "画质 未知" : `画质 ${status.slice(5)}p`, count: counts[status] ?? 0 };
    return null;
  })();

  const runBatch = async () => {
    if (!playlistId) return;
    setBusy(true);
    try {
      const result = await startBatchSearch(playlistId);
      toast.show(`已开始为 ${result.total} 部缺片寻片`);
      await films.reload();
    } catch (error) {
      toast.show(error instanceof ApiError ? error.message : "寻片任务创建失败");
    } finally {
      setBusy(false);
    }
  };

  const runRange = async (event: Event) => {
    event.preventDefault();
    const start = Number(range.start);
    const end = Number(range.end || range.start);
    if (!playlistId || !start || !end) return;
    if (end < start) {
      toast.show("结束序号不能小于起始序号");
      return;
    }
    setBusy(true);
    try {
      const result = await api<SearchTaskStarted>("/api/search-tasks", {
        method: "POST",
        body: { playlist_id: playlistId, scope: "range", range_start: start, range_end: end },
      });
      toast.show(`已开始为序号 ${start}–${end} 寻片（${result.total} 部）`);
      await films.reload();
    } catch (error) {
      toast.show(error instanceof ApiError ? error.message : "寻片任务创建失败");
    } finally {
      setBusy(false);
    }
  };

  // “可升级”筛选下显示勾选框，最多选 UPGRADE_BATCH_MAX 部，一起做升级搜索。
  const upgradeMode = status === "issue:upgradable";
  const pageIds = data?.items.map((film) => film.id) ?? [];
  const selected = picked.filter((id) => pageIds.includes(id));
  const togglePick = (id: number) => {
    if (!selected.includes(id) && selected.length >= UPGRADE_BATCH_MAX) {
      toast.show(`一次最多选 ${UPGRADE_BATCH_MAX} 部`);
      return;
    }
    setPicked((current) => (current.includes(id) ? current.filter((item) => item !== id) : [...current, id]));
  };
  const runUpgrade = async () => {
    if (!selected.length) return;
    setBusy(true);
    try {
      const result = await api<FilmsUpgradeStarted>("/api/films/upgrade-search", { method: "POST", body: { ids: selected }, timeoutMs: 60000 });
      toast.show(`已开始为 ${result.started} 部影片找更高画质${result.skipped.length ? `，跳过 ${result.skipped.length} 部（${result.skipped[0].reason}）` : ""}`);
      setPicked([]);
      await films.reload();
    } catch (error) {
      toast.show(error instanceof ApiError ? error.message : "升级搜索创建失败");
    } finally {
      setBusy(false);
    }
  };

  const openFilm = (id: number) => navigate(href(`/films/${id}`, { ...params, page: page > 1 ? page : null }));
  const closeFilm = () => navigate(listHref({}));

  return (
    <main class="page">
      <div class="page-head">
        <h1>书目</h1>
        {data && data.playlists.length > 1 ? (
          <select
            class="page-head-select"
            aria-label="片单"
            value={showAll ? "all" : playlist || ""}
            onChange={(event) => {
              const value = (event.target as HTMLSelectElement).value;
              rememberCurrentPlaylist(value);
              navigate(href("/films", { ...params, playlist: value, page: null }));
            }}
          >
            <option value="all">全部片单</option>
            {data.playlists.map((item) => (
              <option key={item.id} value={String(item.id)}>
                {item.name} · {item.item_count} 部
              </option>
            ))}
          </select>
        ) : data?.playlists[0] ? (
          <span class="page-head-sub">
            {data.playlists[0].name} · {data.playlists[0].item_count} 部
          </span>
        ) : null}
        <span class="grow" />
        <a class="btn" href={href("/complete")} title="已入馆影片所属系列、导演作品里还缺的影片">
          补全
        </a>
        <button class="btn" type="button" onClick={() => setImporting(true)}>
          导入片单
        </button>
        <button
          class="btn btn-primary"
          type="button"
          disabled={busy || !playlistId || !counts?.missing || (counts?.searching ?? 0) > 0}
          onClick={() => void runBatch()}
        >
          {(counts?.searching ?? 0) > 0 ? "寻片进行中" : "为缺片寻片"}
        </button>
      </div>

      <div class="toolbar films-toolbar">
        {counts ? (
          <div class="chips" role="group" aria-label="按状态筛选">
            <a class="chip" aria-current={status === "all" ? "true" : undefined} href={href("/films", { ...params, status: null, page: null })}>
              全部 <span class="count">{counts.all}</span>
            </a>
            {FILTER_ORDER.filter((item) => ALWAYS_SHOWN.includes(item) || counts[item] > 0).map((item) => (
              <a key={item} class="chip" aria-current={status === item ? "true" : undefined} href={href("/films", { ...params, status: item, page: null })}>
                {STATUS_LABELS[item]} <span class="count">{counts[item]}</span>
              </a>
            ))}
            {/* 正在用的标记、观看或画质筛选留在这一行，方便取消。 */}
            {activeSecondary ? (
              <a class="chip" aria-current="true" href={href("/films", { ...params, status: null, page: null })} title={`取消“${activeSecondary.label}”筛选`}>
                {activeSecondary.label} <span class="count">{activeSecondary.count}</span> ×
              </a>
            ) : null}
            {issueKeys.length || watchKeys.length || tierKeys.length ? (
              <details class="more-filters">
                <summary class="btn">更多筛选</summary>
                <div class="panel card">
                  {issueKeys.length ? (
                    <>
                      <h3>标记</h3>
                      <div class="chips">
                        {issueKeys.map((issue) => (
                          <a
                            key={issue}
                            class={`chip chip-small ${UPGRADE_ISSUES.includes(issue) ? "chip-upgrade" : "chip-issue"}`}
                            aria-current={status === `issue:${issue}` ? "true" : undefined}
                            href={href("/films", { ...params, status: `issue:${issue}`, page: null })}
                          >
                            {ISSUE_LABELS[issue]} <span class="count">{counts[`issue:${issue}`]}</span>
                          </a>
                        ))}
                      </div>
                    </>
                  ) : null}
                  {watchKeys.length ? (
                    <>
                      <h3>观看</h3>
                      <div class="chips">
                        {watchKeys.map((key) => (
                          <a
                            key={key}
                            class="chip chip-small"
                            aria-current={status === key ? "true" : undefined}
                            href={href("/films", { ...params, status: key, page: null })}
                          >
                            {key === "watch:unwatched" ? "未看" : "已看"} <span class="count">{counts[key]}</span>
                          </a>
                        ))}
                      </div>
                    </>
                  ) : null}
                  {tierKeys.length ? (
                    <>
                      <h3>画质</h3>
                      <div class="chips">
                        {tierKeys.map((tier) => (
                          <a
                            key={tier}
                            class="chip chip-small"
                            aria-current={status === `tier:${tier}` ? "true" : undefined}
                            href={href("/films", { ...params, status: `tier:${tier}`, page: null })}
                          >
                            {tier === "unknown" ? "未知" : `${tier}p`} <span class="count">{counts[`tier:${tier}`]}</span>
                          </a>
                        ))}
                      </div>
                    </>
                  ) : null}
                </div>
              </details>
            ) : null}
          </div>
        ) : (
          <span class="grow" />
        )}
        <input
          class="films-search"
          type="search"
          aria-label="查找影片"
          value={draft}
          placeholder="查找片名、年份或 IMDb"
          onInput={(event) => onSearchInput((event.target as HTMLInputElement).value)}
        />
        <details class="range-search">
          <summary class="btn">按序号寻片</summary>
          <form class="range-form card" onSubmit={(event) => void runRange(event)}>
            <div class="toolbar" style={{ marginBottom: 0 }}>
              <label class="field">
                <span>从</span>
                <input type="number" min={1} value={range.start} onInput={(event) => setRange({ ...range, start: (event.target as HTMLInputElement).value })} style={{ width: "96px" }} />
              </label>
              <label class="field">
                <span>到</span>
                <input type="number" min={1} value={range.end} placeholder={range.start} onInput={(event) => setRange({ ...range, end: (event.target as HTMLInputElement).value })} style={{ width: "96px" }} />
              </label>
              <button class="btn btn-primary" type="submit" disabled={busy || !playlistId || !range.start}>
                寻片
              </button>
            </div>
          </form>
        </details>
        <div class="segmented" role="group" aria-label="显示方式">
          <button type="button" aria-pressed={view === "grid"} onClick={() => navigate(listHref({ view: null }), true)}>
            海报
          </button>
          <button type="button" aria-pressed={view === "list"} onClick={() => navigate(listHref({ view: "list" }), true)}>
            列表
          </button>
        </div>
      </div>

      {films.error && !data ? <ErrorNotice message={`片单读取失败：${films.error.message}`} onRetry={() => void films.reload()} /> : null}

      {!data && !films.error ? (
        <>
          <p class="visually-hidden">正在读取片单……</p>
          <PosterSkeletons count={24} />
        </>
      ) : null}

      {data && !data.items.length ? (
        <EmptyState
          title={query ? "没有匹配的影片" : data.playlists.length ? "这个筛选下没有影片" : "还没有片单"}
          description={query ? "换个搜索词，或清空后查看全部。" : data.playlists.length ? "换个筛选条件，或回到全部。" : "导入一份片单，AutoList 会对照 Emby 找出还缺哪些。"}
        >
          {query || data.playlists.length ? (
            <a class="btn btn-primary" href={href("/films", { ...params, status: null, q: null, page: null })}>
              查看全部
            </a>
          ) : (
            <button class="btn btn-primary" type="button" onClick={() => setImporting(true)}>
              导入片单
            </button>
          )}
        </EmptyState>
      ) : null}

      {data && upgradeMode && data.items.length ? (
        <div class="upgrade-bar" role="group" aria-label="批量升级">
          <span class="muted">画质低于 2160p 的已入馆影片 · 最多选 {UPGRADE_BATCH_MAX} 部</span>
          <span class="actions">
            <button class="btn btn-small" type="button" disabled={busy} onClick={() => setPicked(pageIds.slice(0, UPGRADE_BATCH_MAX))}>
              选前 {Math.min(UPGRADE_BATCH_MAX, pageIds.length)} 部
            </button>
            <button class="btn btn-small" type="button" disabled={busy || !selected.length} onClick={() => setPicked([])}>清除</button>
            <button class="btn btn-small btn-primary" type="button" disabled={busy || !selected.length} onClick={() => void runUpgrade()}>
              找更高画质{selected.length ? `（${selected.length}）` : ""}
            </button>
          </span>
        </div>
      ) : null}

      {data && data.items.length && view === "grid" ? (
        <div class="film-wall">
          {data.items.map((film) => (
            <div key={film.id} class={upgradeMode ? "film-pick" : "film-pick-plain"}>
            {upgradeMode ? (
              <input
                type="checkbox"
                class="film-pick-box"
                checked={selected.includes(film.id)}
                aria-label={`选择 ${film.title}`}
                onChange={() => togglePick(film.id)}
              />
            ) : null}
            <button
              type="button"
              class="film-card"
              data-film={film.id}
              aria-current={route.filmId === film.id ? "true" : undefined}
              aria-label={`${film.title}，${film.status_label}${film.issue_labels.length ? `，${film.issue_labels.join("，")}` : ""}`}
              onClick={() => openFilm(film.id)}
            >
              <Poster
                id={film.id}
                title={film.title}
                rank={film.rank_no}
                url={film.poster_url}
                status={film.status}
                issues={film.issues}
              />
              <span class="shelf-rail" aria-hidden="true" />
              <span class="film-card-title">{film.title}</span>
              <span class="film-card-sub num">{film.year ?? "—"}</span>
            </button>
            </div>
          ))}
        </div>
      ) : null}

      {data && data.items.length && view === "list" ? (
        <table class="film-table">
          <thead>
            <tr>
              {upgradeMode ? <th scope="col"><span class="visually-hidden">选择</span></th> : null}
              <th scope="col">序号</th>
              <th scope="col">影片</th>
              <th scope="col">年份</th>
              <th scope="col" class="col-optional">IMDb</th>
              <th scope="col">{upgradeMode ? "现有画质" : "状态"}</th>
            </tr>
          </thead>
          <tbody>
            {data.items.map((film) => (
              <tr key={film.id} onClick={() => openFilm(film.id)}>
                {upgradeMode ? (
                  <td onClick={(event) => event.stopPropagation()}>
                    <input
                      type="checkbox"
                      checked={selected.includes(film.id)}
                      aria-label={`选择 ${film.title}`}
                      onChange={() => togglePick(film.id)}
                    />
                  </td>
                ) : null}
                <td class="mono">{film.rank_no ?? "—"}</td>
                <td class="title-cell">
                  <a
                    href={href(`/films/${film.id}`, { ...params, page: page > 1 ? page : null })}
                    onClick={(event) => event.stopPropagation()}
                    style={{ color: "inherit", textDecoration: "none" }}
                  >
                    <strong>{film.title}</strong>
                  </a>
                  <span>{film.original_title}</span>
                </td>
                <td class="num">{film.year ?? "—"}</td>
                <td class="mono col-optional">{film.imdb_id ?? "—"}</td>
                <td>
                  {upgradeMode ? (
                    <span class="mono">{film.library_tier ? `${film.library_tier}p` : "—"}</span>
                  ) : (
                    <span style={{ display: "inline-flex", gap: "6px", flexWrap: "wrap" }}>
                      <StatusBadge status={film.status} />
                      <IssueBadges issues={film.issues} />
                    </span>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      ) : null}

      {data && data.pages > 1 ? (
        <nav class="pager" aria-label="分页">
          <span class="muted">
            第 {data.page} / {data.pages} 页 · 共 {data.total} 部
          </span>
          <span class="actions">
            <a class="btn" aria-disabled={data.page <= 1} href={data.page > 1 ? listHref({ page: data.page - 1 }) : undefined}>
              上一页
            </a>
            <a class="btn" aria-disabled={data.page >= data.pages} href={data.page < data.pages ? listHref({ page: data.page + 1 }) : undefined}>
              下一页
            </a>
          </span>
        </nav>
      ) : null}

      {importing ? (
        <ImportDialog
          onClose={() => setImporting(false)}
          onImported={(result) => {
            toast.show(result.recognition_task_id ? `已导入 ${result.count} 部，开始识别 TMDB` : `已导入 ${result.count} 部${result.recognition_note ? `：${result.recognition_note}` : ""}`);
            navigate(href("/films", { playlist: result.id }));
          }}
        />
      ) : null}

      {route.filmId !== null ? <FilmDrawer key={route.filmId} id={route.filmId} onClose={closeFilm} onChanged={() => void films.reload()} /> : null}
    </main>
  );
}
