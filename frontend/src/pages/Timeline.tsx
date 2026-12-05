import { api } from "../api";
import { useLoad } from "../hooks";
import { href, navigate, type Route } from "../router";
import type { Timeline, TimelineEvent } from "../types";
import { History } from "./History";
import { ListSkeleton } from "../components/Skeleton";
import { EmptyState, ErrorNotice } from "../components/StateViews";
import { TaskDrawer } from "./TaskDrawer";

type Kind = "all" | "films" | "system";

const KIND_LABELS: Record<Kind, string> = { all: "全部", films: "影片", system: "系统" };
const LEVEL_COLORS: Record<TimelineEvent["level"], string> = {
  info: "var(--muted)",
  success: "var(--st-in_library-fg)",
  warning: "var(--st-candidates-fg)",
  error: "var(--issue-fg)",
};

/** 账页上的批注章：只给值得一眼看到的几类事件盖章，其余仍用小圆点。 */
const stampOf = (event: TimelineEvent): { label: string; className: string } | null => {
  if (event.kind === "library" && event.level === "success") return { label: "入藏", className: "st-in_library" };
  if (event.kind === "submit") {
    return event.level === "error" || event.level === "warning"
      ? { label: "失败", className: "st-issue" }
      : { label: "提交", className: "st-downloading" };
  }
  if (event.level === "error") return { label: "异常", className: "st-issue" };
  return null;
};

const dayKey = (value: string | null): string => {
  if (!value) return "unknown";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "unknown";
  return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, "0")}-${String(date.getDate()).padStart(2, "0")}`;
};

const dayLabel = (key: string): string => {
  if (key === "unknown") return "时间未知";
  const today = dayKey(new Date().toISOString());
  const yesterday = dayKey(new Date(Date.now() - 86400000).toISOString());
  if (key === today) return "今天";
  if (key === yesterday) return "昨天";
  const [, month, day] = key.split("-");
  return `${Number(month)} 月 ${Number(day)} 日`;
};

const timeLabel = (value: string | null): string => {
  if (!value) return "—";
  const date = new Date(value);
  return Number.isNaN(date.getTime())
    ? "—"
    : new Intl.DateTimeFormat("zh-CN", { hour: "2-digit", minute: "2-digit" }).format(date);
};

export function Timeline({ route }: { route: Route }) {
  const view = route.query.get("view") === "history" ? "history" : "timeline";
  const taskParam = route.query.get("task");
  const taskId = taskParam && /^\d+$/.test(taskParam) ? Number(taskParam) : null;
  const kind = (["films", "system"].includes(route.query.get("type") || "") ? route.query.get("type") : "all") as Kind;
  const baseQuery = { type: kind === "all" ? null : kind };
  const events = useLoad<{ items: TimelineEvent[] }>(
    (signal) => api<Timeline>(`/api/timeline?type=${kind}`, { signal }),
    [kind],
    // 有进行中的寻片或识别时 10 秒刷新一次，否则 60 秒。
    (data) => (data?.items.some((event) => /进行中|排队中/.test(event.detail)) ? 10000 : 60000),
    `timeline:${kind}`,
  );

  const groups: { key: string; items: TimelineEvent[] }[] = [];
  for (const event of events.data?.items || []) {
    const key = dayKey(event.at);
    const last = groups[groups.length - 1];
    if (last && last.key === key) last.items.push(event);
    else groups.push({ key, items: [event] });
  }

  const tabs = (
    <div class="segmented tabs" role="tablist" aria-label="馆志视图">
      <a role="tab" aria-selected={view === "timeline"} class="tab-link" href={href("/timeline")}>
        时间线
      </a>
      <a role="tab" aria-selected={view === "history"} class="tab-link" href={href("/timeline", { view: "history" })}>
        提交记录
      </a>
    </div>
  );

  if (view === "history") {
    return (
      <main class="page page-narrow">
        <div class="page-head">
          <h1>馆志</h1>
          <span class="grow" />
          {tabs}
        </div>
        <History />
      </main>
    );
  }

  return (
    <main class="page page-narrow">
      <div class="page-head">
        <h1>馆志</h1>
        <span class="grow" />
        {tabs}
      </div>
      <div class="chips" role="group" aria-label="按类型筛选">
        {(Object.keys(KIND_LABELS) as Kind[]).map((item) => (
          <a key={item} class="chip" aria-current={kind === item ? "true" : undefined} href={href("/timeline", { type: item === "all" ? null : item })}>
            {KIND_LABELS[item]}
          </a>
        ))}
        <a class="chip" href={href("/settings/logs")}>
          诊断日志
        </a>
      </div>

      {events.error && !events.data ? <ErrorNotice message={`馆志读取失败：${events.error.message}`} onRetry={() => void events.reload()} /> : null}
      {!events.data && !events.error ? <ListSkeleton rows={8} /> : null}
      {events.data && !events.data.items.length ? <EmptyState title="馆志里还没有记录" description="寻片、提交、入馆都会记在这里。" /> : null}

      {groups.map((group) => (
        <section key={group.key} class="timeline-day" aria-label={dayLabel(group.key)}>
          <h2 class="section-title timeline-date">{dayLabel(group.key)}</h2>
          <ol class="timeline card">
            {group.items.map((event) => {
              const stamp = stampOf(event);
              return (
              <li key={event.id} class="timeline-item">
                <span class="mono muted timeline-time">{timeLabel(event.at)}</span>
                {stamp ? (
                  <span class={`badge timeline-stamp ${stamp.className}`}>{stamp.label}</span>
                ) : (
                  <span class="timeline-mark"><span class="dot" style={{ color: LEVEL_COLORS[event.level] }} aria-hidden="true" /></span>
                )}
                <span class="timeline-text">
                  {event.task_id ? (
                    <a class="timeline-title" href={href("/timeline", { ...baseQuery, task: event.task_id })}>
                      {event.title}
                    </a>
                  ) : event.film_id ? (
                    <a class="timeline-title" href={href(`/films/${event.film_id}`)}>
                      {event.title}
                    </a>
                  ) : (
                    <strong class="timeline-title">{event.title}</strong>
                  )}
                  {event.detail ? <span class="timeline-detail">{event.detail}</span> : null}
                </span>
              </li>
              );
            })}
          </ol>
        </section>
      ))}

      {taskId !== null ? (
        <TaskDrawer
          key={taskId}
          id={taskId}
          onClose={() => navigate(href("/timeline", baseQuery))}
          onChanged={() => void events.reload()}
        />
      ) : null}
    </main>
  );
}
