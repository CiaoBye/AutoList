import { useEffect, useRef, useState } from "preact/hooks";
import { api, ApiError } from "../api";
import { CandidateRow } from "../components/CandidateRow";
import { CandidateTools } from "../components/CandidateTools";
import { ExcludedPanel } from "../components/ExcludedPanel";
import { Poster } from "../components/Poster";
import { CardsSkeleton } from "../components/Skeleton";
import { EmptyState, ErrorNotice } from "../components/StateViews";
import { IssueBadges, StatusBadge } from "../components/StatusBadge";
import { formatSize, rankDigits } from "../format";
import { useLoad, useToast } from "../hooks";
import { readLastPick, rememberLastPick } from "../lastPick";
import { href, navigate, type Route } from "../router";
import type { SelectionItem, PickBucket, PickItem, PickPage, SubmitResult, SubmitStatus } from "../types";
import { confirmDialog, releaseConfirm } from "../components/ConfirmDialog";

const BUCKET_LABELS: Record<PickBucket | "all", string> = {
  all: "全部",
  candidates: "待挑选",
  selected: "已选定",
  upgrade: "升级",
  no_eligible: "等待资源",
  stalled: "下载停滞",
};
const BUCKETS: (PickBucket | "all")[] = ["all", "candidates", "selected", "upgrade", "stalled", "no_eligible"];

/** 候选列表最上面的“原来的”：升级的影片现有的版本，下载停滞的影片原来提交的下载，用单独的颜色标出。 */
function CurrentReleases({ film }: { film: PickItem }) {
  if ((film.bucket !== "upgrade" && film.bucket !== "stalled") || !film.current.length) return null;
  const upgrade = film.bucket === "upgrade";
  return (
    <>
      {film.current.map((release, index) => (
        <div key={`${release.name}-${index}`} class="current-row">
          <span class="current-tag">{upgrade ? "现有版本" : "原来的下载"}</span>
          <span class="mono current-name">{release.name}</span>
          <span class="current-meta">
            {[
              release.resolution,
              release.site,
              release.percent != null ? `已下 ${release.percent}%` : null,
              release.idle_hours ? `停滞 ${release.idle_hours} 小时` : null,
              release.size ? formatSize(release.size) : null,
            ].filter(Boolean).join(" · ")}
          </span>
        </div>
      ))}
    </>
  );
}

const selectionTitle = (item: SelectionItem): string => item.tmdb_title || item.chinese_title || item.original_title;

function describeResult(result: SubmitResult): string {
  const parts = [`已提交 ${result.submitted} 部`];
  if (result.skipped.length) {
    const reasons = [...new Set(result.skipped.map((item) => item.reason))].join("、");
    parts.push(`跳过 ${result.skipped.length} 部（${reasons}）`);
  }
  if (result.needs_research) parts.push(`${result.needs_research} 个候选已过期，需要重新寻片`);
  if (result.blocked_unknown.length) parts.push(`${result.blocked_unknown.length} 部无法确认 Emby 状态，已暂缓`);
  if (result.removed.length) parts.push(`${result.removed.length} 个种子已被站点删除，已移出清单，请重新寻片`);
  if (result.blocked_site.length) {
    const reasons = [...new Set(result.blocked_site.map((item) => item.reason))].join("、");
    parts.push(`${result.blocked_site.length} 个无法确认种子仍在站点，已暂缓（${reasons}）`);
  }
  return parts.join("；");
}

const EXPIRY_KEY = "autolist.pick.expiry-dismissed";

/** 没选定的候选在 24 小时内就要被自动清除的影片（已选定的不算）。 */
const expiringSoon = (items: PickItem[]): PickItem[] =>
  items.filter(
    (film) =>
      film.candidates_expire_at &&
      new Date(film.candidates_expire_at).getTime() - Date.now() <= 86400000 &&
      film.candidates.some((candidate) => !candidate.in_selection),
  );

function PickGroup({ film, busy, onToggle, onSearch, onRelease, onClear, onDismiss }: {
  film: PickItem;
  busy: boolean;
  onToggle: (candidateId: string) => void;
  onSearch: (filmId: number) => void;
  onRelease: (film: PickItem, candidate: PickItem["excluded_candidates"][number]) => void;
  onClear: (filmId: number) => void;
  onDismiss: (filmId: number) => void;
}) {
  const expired = film.issues.includes("context_expired");
  return (
    <section class="card pick-group" id={`pick-card-${film.id}`} aria-labelledby={`pick-${film.id}`}>
      <div class="pick-side">
      <a class="pick-film" href={href(`/films/${film.id}`)}>
        <span class="pick-poster">
          <Poster id={film.id} title={film.title} url={film.poster_url} />
        </span>
        <span class="pick-film-text">
          <span class={`mono muted pick-rank${film.rank_no ? " rank-no" : ""}`}>{film.rank_no ? rankDigits(film.rank_no) : "—"}</span>
          <strong id={`pick-${film.id}`} class="serif">{film.title}</strong>
          <span class="muted pick-film-sub">
            {film.original_title} · {film.year ?? "—"}
          </span>
          <span class="pick-badges">
            {/* 下载停滞本身就是“下载中”的一种，只显示停滞这一个标签。 */}
            {film.status === "candidates" || film.status === "selected" || film.bucket === "stalled" ? null : <StatusBadge status={film.status} />}
            <IssueBadges issues={film.issues.filter((issue) => issue !== "context_expired" && issue !== "upgrade_ready")} />
          </span>
        </span>
      </a>
      <CandidateTools
        canClear={film.status === "selected" && film.candidates.some((candidate) => !candidate.in_selection)}
        failed={film.issues.includes("submit_failed")}
        busy={busy}
        onClear={() => onClear(film.id)}
        onDismiss={() => onDismiss(film.id)}
        />
      </div>
      <div class="pick-body">
        {expired ? (
          <div class="notice notice-bad">
            候选已过期
            <button class="btn btn-small" type="button" disabled={busy} onClick={() => onSearch(film.id)}>
              重新寻片
            </button>
          </div>
        ) : null}
        {film.bucket === "no_eligible" ? (
          <ExcludedPanel
            summary={film.excluded_summary}
            count={film.excluded_count}
            candidates={film.excluded_candidates}
            nextSearchAt={film.next_search_at}
            busy={busy}
            onRelease={(candidate) => onRelease(film, candidate)}
            identity={film.identity_flag}
            identityHref={href(`/films/${film.id}`)}
          >
            <button class="btn btn-small" type="button" disabled={busy} onClick={() => onSearch(film.id)}>
              重新寻片
            </button>
            <a class="btn btn-small" href={href("/settings/rules")}>
              查看入馆标准
            </a>
          </ExcludedPanel>
        ) : null}
        <CurrentReleases film={film} />
        {film.candidates.map((candidate) => (
          <CandidateRow key={candidate.id} candidate={candidate} busy={busy} onToggle={onToggle} />
        ))}
      </div>
    </section>
  );
}

export function Pick({ route }: { route: Route }) {
  const toast = useToast();
  const status = (route.query.get("status") as PickBucket | null) || "all";
  const playlist = route.query.get("playlist");
  const [busy, setBusy] = useState(false);
  const [showSelection, setShowSelection] = useState(false);
  const [result, setResult] = useState<string | null>(null);
  const [dismissedExpiry, setDismissedExpiry] = useState<string | null>(() => {
    try {
      return localStorage.getItem(EXPIRY_KEY);
    } catch {
      return null;
    }
  });

  const picks = useLoad<PickPage>(
    (signal) => {
      const search = new URLSearchParams({ status });
      if (playlist) search.set("playlist_id", playlist);
      return api<PickPage>(`/api/picks?${search.toString()}`, { signal });
    },
    [status, playlist],
    // 寻片进行中时定时刷新：每部片搜完就会出现在这里，不必等整批结束。
    (data) => (data?.searching ? 8000 : null),
    `picks:${status}:${playlist}`,
  );
  const selection = useLoad<SelectionItem[]>((signal) => api<SelectionItem[]>("/api/selection", { signal }), [], undefined, "selection");

  // 从别的页面回到挑选台：数据到了就滚到最近一次选定的影片（优先它已选定的那一条），只滚一次。
  const scrolled = useRef(false);
  useEffect(() => {
    if (scrolled.current || !picks.data) return;
    scrolled.current = true;
    const filmId = readLastPick();
    if (!filmId) return;
    const card = document.getElementById(`pick-card-${filmId}`);
    if (!card) return;
    window.requestAnimationFrame(() => (card.querySelector<HTMLElement>(".candidate.is-selected") ?? card).scrollIntoView({ block: "center" }));
  }, [picks.data]);

  const reloadAll = async () => {
    await Promise.all([picks.reload(), selection.reload()]);
  };

  const act = async (run: () => Promise<unknown>, success: string) => {
    setBusy(true);
    try {
      await run();
      toast.show(success);
      await reloadAll();
    } catch (error) {
      toast.show(error instanceof ApiError ? error.message : "操作失败");
    } finally {
      setBusy(false);
    }
  };

  // 选定时记下是哪部影片：切到别的页面再回来，直接滚到它那里。
  const toggle = (candidateId: string) => {
    const film = picks.data?.items.find((item) =>
      item.candidates.some((candidate) => candidate.id === candidateId || candidate.site_options.some((option) => option.id === candidateId)),
    );
    const selected = film?.candidates.some((candidate) => candidate.site_options.some((option) => option.id === candidateId && option.in_selection));
    if (film && !selected) rememberLastPick(film.id);
    void act(() => api(`/api/selection/items/${encodeURIComponent(candidateId)}`, { method: "POST" }), "已更新待入馆清单");
  };
  // 人工放行：确实是这部影片、只是不符合入馆标准的资源，确认后改成“人工确认”并加入待入馆清单。
  const release = async (film: PickItem, candidate: PickItem["excluded_candidates"][number]) => {
    if (!(await confirmDialog(releaseConfirm(film, candidate)))) return;
    rememberLastPick(film.id);
    void act(() => api(`/api/selection/items/${encodeURIComponent(candidate.id)}?force=true`, { method: "POST" }), "已放行并加入待入馆清单");
  };
  const clearCandidates = async (filmId: number) => {
    if (!(await confirmDialog({ title: "清除这部影片没选定的候选？", message: "它会回到缺片，下一批寻片会重新搜（已选定的保留）。", confirmText: "清除" }))) return;
    void act(() => api(`/api/films/${filmId}/clear-candidates`, { method: "POST" }), "已清除没选定的候选");
  };
  const dismissFailure = (filmId: number) =>
    void act(() => api(`/api/films/${filmId}/dismiss-failure`, { method: "POST" }), "已忽略提交失败（提交记录保留）");
  const search = (filmId: number) =>
    void act(() => api(`/api/films/${filmId}/search`, { method: "POST" }), "已开始寻片，完成后会回到这里");

  // 提交请求等不到答复（超时、断网）时，服务端往往还在继续提交：等它结束后再刷新，结果看馆志的提交记录。
  const waitForSubmission = async (): Promise<boolean> => {
    for (let attempt = 0; attempt < 200; attempt += 1) {
      await new Promise((resolve) => window.setTimeout(resolve, 3000));
      try {
        const status = await api<SubmitStatus>("/api/selection/submit-status");
        if (!status.running) return true;
      } catch {
        // 暂时读不到：继续等。
      }
    }
    return false;
  };

  const submit = async () => {
    setBusy(true);
    setResult(null);
    try {
      const outcome = await api<SubmitResult>("/api/selection/submit", { method: "POST", timeoutMs: 180000 });
      const message = describeResult(outcome);
      setResult(message);
      toast.show(message);
      await reloadAll();
    } catch (error) {
      let message = error instanceof ApiError ? error.message : "提交失败";
      if (error instanceof ApiError && error.status === 0) {
        setResult("提交还在后台进行，结束后会自动刷新……");
        const finished = await waitForSubmission();
        message = finished ? "提交已结束，具体结果请看馆志的提交记录" : "提交仍未结束，请稍后到馆志的提交记录查看";
      }
      setResult(message);
      toast.show(message);
      await reloadAll();
    } finally {
      setBusy(false);
    }
  };

  const data = picks.data;
  const expiring = data ? expiringSoon(data.items) : [];
  const expiryKey = expiring.map((film) => `${film.id}:${film.candidates_expire_at}`).join(",");
  const items = selection.data || [];
  const totalSize = items.reduce((sum, item) => sum + (item.size || 0), 0);
  const expiredInSelection = items.filter((item) => !item.context_available).length;
  // 影片已入馆的选择：提交时会被跳过，不算待提交；清单里照常列出，由你决定是否移出。
  const inLibrary = items.filter((item) => item.library_state === "in_library").length;
  // Transmission 里已经在下载的（含提交超时、其实已添加的）：提交时同样会跳过。
  const alreadyDownloading = items.filter((item) => item.library_state !== "in_library" && item.downloading).length;
  const skipped = inLibrary + alreadyDownloading;
  const submittable = items.filter((item) => item.context_available && item.library_state !== "in_library" && !item.downloading).length;

  return (
    <main class="page page-reading">
      <div class="page-head">
        <h1>遴选</h1>
        <span class="grow" />
        {data && data.playlists.length > 1 ? (
          <label class="field">
            <span>片单</span>
            <select
              value={playlist || ""}
              onChange={(event) => navigate(href("/pick", { status: status === "all" ? null : status, playlist: (event.target as HTMLSelectElement).value || null }))}
            >
              <option value="">全部片单</option>
              {data.playlists.map((item) => (
                <option key={item.id} value={String(item.id)}>
                  {item.name}
                </option>
              ))}
            </select>
          </label>
        ) : null}
      </div>

      {data ? (
        <div class="chips" role="group" aria-label="按挑选状态筛选">
          {/* 没有影片的分组不显示（正在用的那个保留，方便取消）。 */}
          {BUCKETS.filter((bucket) => bucket === "all" || bucket === status || data.counts[bucket] > 0).map((bucket) => (
            <a
              key={bucket}
              class={`chip${bucket === "no_eligible" ? " chip-issue" : ""}`}
              aria-current={status === bucket ? "true" : undefined}
              href={href("/pick", { status: bucket === "all" ? null : bucket, playlist })}
            >
              {BUCKET_LABELS[bucket]} <span class="count">{data.counts[bucket]}</span>
            </a>
          ))}
        </div>
      ) : null}

      {expiring.length && dismissedExpiry !== expiryKey ? (
        <div class="notice" role="status">
          <span>
            {expiring.length} 部影片没选定的候选将在 24 小时内自动清除（{expiring.slice(0, 3).map((film) => film.title).join("、")}
            {expiring.length > 3 ? " 等" : ""}），清除后它们回到缺片，之后重新寻片；已选定的保留
          </span>
          <button
            class="btn btn-small"
            type="button"
            onClick={() => {
              setDismissedExpiry(expiryKey);
              try {
                localStorage.setItem(EXPIRY_KEY, expiryKey);
              } catch {
                /* 记不住也没关系，下次再提醒 */
              }
            }}
          >
            知道了
          </button>
        </div>
      ) : null}

      {data?.searching ? (
        <div class="notice pick-searching" role="status">
          <span>
            寻片进行中 <span class="num">{data.searching.completed} / {data.searching.total}</span>，搜完的影片会陆续出现在这里
          </span>
          <a class="btn btn-small" href={href("/timeline", { task: data.searching.task_id })}>
            查看进度
          </a>
        </div>
      ) : null}

      {picks.error && !data ? <ErrorNotice message={`遴选读取失败：${picks.error.message}`} onRetry={() => void picks.reload()} /> : null}
      {!data && !picks.error ? <CardsSkeleton cards={3} /> : null}

      {data && !data.items.length && !data.searching ? (
        <EmptyState
          title={status === "all" ? "遴选暂无待选资源" : `没有“${BUCKET_LABELS[status]}”的影片`}
          description={status === "all" ? "缺片寻完片后，候选会出现在这里，由你挑选。" : "换个分组，或回到全部。"}
        >
          <a class="btn btn-primary" href={status === "all" ? href("/") : href("/pick")}>
            {status === "all" ? "回到藏馆寻片" : "查看全部"}
          </a>
        </EmptyState>
      ) : null}

      <div class="pick-list">
        {data?.items.map((film) => (
          <PickGroup key={film.id} film={film} busy={busy} onToggle={toggle} onSearch={search} onRelease={release} onClear={clearCandidates} onDismiss={dismissFailure} />
        ))}
      </div>

      {result ? (
        <div class="notice pick-result" role="status">
          提交结果：{result}
          <a class="btn btn-small" href={href("/timeline")}>
            查看馆志
          </a>
        </div>
      ) : null}

      {items.length ? (
        <aside class="tray" aria-label="待入馆清单">
          <div class="tray-panel">
          {showSelection ? (
            <ul class="tray-list">
              {items.map((item) => (
                <li key={item.id}>
                  <span class="tray-item-text">
                    <strong>{selectionTitle(item)}</strong>
                    <span>
                      {item.site_name || "未知站点"} · <span class="mono">{formatSize(item.size)}</span>
                      {item.library_state === "in_library" ? " · 影片已入馆，提交时会跳过" : item.downloading ? " · Transmission 里已在下载，提交时会跳过" : ""}
                      {item.context_available ? "" : " · 已过期，需要重新寻片"}
                    </span>
                  </span>
                  <button class="btn btn-small" type="button" disabled={busy} onClick={() => toggle(item.id)}>
                    移出
                  </button>
                </li>
              ))}
            </ul>
          ) : null}
          <div class="tray-bar">
            <span class="tray-summary">
              <strong>
                待入馆清单 · {items.length} 部 · <span class="mono">{formatSize(totalSize)}</span>
              </strong>
              {expiredInSelection || skipped ? (
                <span>
                  {[
                    inLibrary ? `${inLibrary} 部已入馆` : "",
                    alreadyDownloading ? `${alreadyDownloading} 部已在下载` : "",
                    expiredInSelection ? `${expiredInSelection} 部已过期` : "",
                  ].filter(Boolean).join(" · ")}
                  {skipped ? "（已入馆、已在下载的提交时会跳过）" : ""}
                </span>
              ) : null}
            </span>
            <button class="btn" type="button" aria-expanded={showSelection} onClick={() => setShowSelection((value) => !value)}>
              {showSelection ? "收起清单" : "查看清单"}
            </button>
            <button class="btn btn-primary btn-large" type="button" disabled={busy || submittable === 0} onClick={() => void submit()}>
              {busy ? "处理中…" : "提交入馆"}
            </button>
          </div>
          </div>
        </aside>
      ) : null}
    </main>
  );
}
