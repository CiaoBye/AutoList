import { api } from "../api";
import { ListSkeleton } from "../components/Skeleton";
import { EmptyState, ErrorNotice } from "../components/StateViews";
import { useLoad } from "../hooks";
import { href, navigate, type Route } from "../router";
import type { Timeline as TimelineData, TimelineEvent } from "../types";
import { History } from "./History";
import { TaskDrawer } from "./TaskDrawer";

type Kind = "all" | "films" | "system";
const KIND_LABELS: Record<Kind, string> = { all: "全部", films: "影片", system: "系统" };
const LEVEL_COLORS: Record<TimelineEvent["level"], string> = { info: "var(--muted)", success: "var(--st-in_library-fg)", warning: "var(--st-candidates-fg)", error: "var(--issue-fg)" };

const stampOf = (ev: TimelineEvent) => {
  if (ev.kind === "library" && ev.level === "success") return { label: "入藏", className: "st-in_library" };
  if (ev.kind === "submit") return ev.level === "error" || ev.level === "warning" ? { label: "失败", className: "st-issue" } : { label: "提交", className: "st-downloading" };
  return ev.level === "error" ? { label: "异常", className: "st-issue" } : null;
};

const dayKey = (v: string | null): string => {
  const d = v ? new Date(v) : null;
  return !d || Number.isNaN(d.getTime()) ? "unknown" : `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
};

const dayLabel = (key: string): string => {
  if (key === "unknown") return "时间未知";
  if (key === dayKey(new Date().toISOString())) return "今天";
  if (key === dayKey(new Date(Date.now() - 86400000).toISOString())) return "昨天";
  const [, m, d] = key.split("-");
  return `${Number(m)} 月 ${Number(d)} 日`;
};

const timeLabel = (v: string | null): string => {
  const d = v ? new Date(v) : null;
  return !d || Number.isNaN(d.getTime()) ? "—" : new Intl.DateTimeFormat("zh-CN", { hour: "2-digit", minute: "2-digit" }).format(d);
};

export function Timeline({ route }: { route: Route }) {
  const view = route.query.get("view") === "history" ? "history" : "timeline";
  const taskParam = route.query.get("task");
  const taskId = taskParam && /^\d+$/.test(taskParam) ? Number(taskParam) : null;
  const kind = (["films", "system"].includes(route.query.get("type") || "") ? route.query.get("type") : "all") as Kind;
  const baseQuery = { type: kind === "all" ? null : kind };
  const events = useLoad<{ items: TimelineEvent[] }>((signal) => api<TimelineData>(`/api/timeline?type=${kind}`, { signal }), [kind], (d) => (d?.items.some((e) => /进行中|排队中/.test(e.detail)) ? 10000 : 60000), `timeline:${kind}`);

  const groups: { key: string; items: TimelineEvent[] }[] = [];
  for (const ev of events.data?.items || []) {
    const key = dayKey(ev.at);
    const last = groups[groups.length - 1];
    if (last && last.key === key) last.items.push(ev); else groups.push({ key, items: [ev] });
  }

  return (
    <main class="page page-narrow">
      <div class="page-head">
        <h1>馆志</h1><span class="grow" />
        <div class="segmented tabs" role="tablist" aria-label="馆志视图">
          <a role="tab" aria-selected={view === "timeline"} class="tab-link" href={href("/timeline")}>时间线</a>
          <a role="tab" aria-selected={view === "history"} class="tab-link" href={href("/timeline", { view: "history" })}>提交记录</a>
        </div>
      </div>
      {view === "history" ? <History /> : (
        <>
          <div class="chips" role="group" aria-label="按类型筛选">
            {(Object.keys(KIND_LABELS) as Kind[]).map((item) => (
              <a key={item} class="chip" aria-current={kind === item ? "true" : undefined} href={href("/timeline", { type: item === "all" ? null : item })}>{KIND_LABELS[item]}</a>
            ))}
            <a class="chip" href={href("/settings/logs")}>诊断日志</a>
          </div>
          {events.error && !events.data ? <ErrorNotice message={`馆志读取失败：${events.error.message}`} onRetry={() => void events.reload()} /> : null}
          {!events.data && !events.error ? <ListSkeleton rows={8} /> : null}
          {events.data && !events.data.items.length ? <EmptyState title="馆志里还没有记录" description="寻片、提交、入馆都会记在这里。" /> : null}
          {groups.map((group) => (
            <section key={group.key} class="timeline-day" aria-label={dayLabel(group.key)}>
              <h2 class="section-title timeline-date">{dayLabel(group.key)}</h2>
              <ol class="timeline card">
                {group.items.map((ev) => {
                  const stamp = stampOf(ev);
                  return (
                    <li key={ev.id} class="timeline-item">
                      <span class="mono muted timeline-time">{timeLabel(ev.at)}</span>
                      {stamp ? <span class={`badge timeline-stamp ${stamp.className}`}>{stamp.label}</span> : <span class="timeline-mark"><span class="dot" style={{ color: LEVEL_COLORS[ev.level] }} aria-hidden="true" /></span>}
                      <span class="timeline-text">
                        {ev.task_id ? <a class="timeline-title" href={href("/timeline", { ...baseQuery, task: ev.task_id })}>{ev.title}</a>
                          : ev.film_id ? <a class="timeline-title" href={href(`/films/${ev.film_id}`)}>{ev.title}</a>
                          : <strong class="timeline-title">{ev.title}</strong>}
                        {ev.detail ? <span class="timeline-detail">{ev.detail}</span> : null}
                      </span>
                    </li>
                  );
                })}
              </ol>
            </section>
          ))}
          {taskId !== null ? <TaskDrawer key={taskId} id={taskId} onClose={() => navigate(href("/timeline", baseQuery))} onChanged={() => void events.reload()} /> : null}
        </>
      )}
    </main>
  );
}
