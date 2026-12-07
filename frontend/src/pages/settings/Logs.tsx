import { useEffect, useRef, useState } from "preact/hooks";
import { api, ApiError } from "../../api";
import { confirmDialog } from "../../components/ConfirmDialog";
import { useLoad, useToast } from "../../hooks";
import type { LogEvent } from "../../types";
import { clock, dayLabel, describe, eventLabel, LEVEL_CLASS, LEVEL_TEXT, levelOf } from "./logText";
import { SectionHead, useAction } from "./shared";

const PAGE_SIZE = 100;
const LEVEL_FILTERS = [{ value: "", label: "全部" }, { value: "WARNING", label: "警告" }, { value: "ERROR", label: "错误" }];

interface Row { key: string; day: string; events: LogEvent[]; }

const buildRows = (events: LogEvent[], collapse: boolean): Row[] => {
  const rows: Row[] = [];
  events.forEach((ev, idx) => {
    const day = dayLabel(ev.ts);
    const last = rows[rows.length - 1];
    if (collapse && last && last.day === day && last.events[0].event === ev.event && levelOf(last.events[0]) === levelOf(ev)) last.events.push(ev);
    else rows.push({ key: `${ev.ts}-${idx}`, day, events: [ev] });
  });
  return rows;
};

const detailFields = (ev: LogEvent): [string, string][] =>
  Object.entries(ev).filter(([k, v]) => !["ts", "level", "event"].includes(k) && v !== null && v !== undefined && v !== "").map(([k, v]) => [k, typeof v === "object" ? JSON.stringify(v) : String(v)]);

export function Logs() {
  const toast = useToast();
  const [level, setLevel] = useState("");
  const [query, setQuery] = useState("");
  const [appliedQuery, setAppliedQuery] = useState("");
  const [collapse, setCollapse] = useState(true);
  const [open, setOpen] = useState<string | null>(null);
  const [older, setOlder] = useState<LogEvent[]>([]);
  const [exhausted, setExhausted] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const debounce = useRef<number | undefined>(undefined);
  const filter = `limit=${PAGE_SIZE}&level=${encodeURIComponent(level)}&query=${encodeURIComponent(appliedQuery)}`;
  const first = useLoad<LogEvent[]>((signal) => api<LogEvent[]>(`/api/logs/events?${filter}`, { signal }), [filter]);
  const { busy, run } = useAction();

  useEffect(() => () => window.clearTimeout(debounce.current), []);
  useEffect(() => { setOlder([]); setExhausted(Boolean(first.data && first.data.length < PAGE_SIZE)); setOpen(null); }, [first.data]);

  const events = [...(first.data || []), ...older];
  const rows = buildRows(events, collapse);

  const loadMore = async () => {
    const oldest = events[events.length - 1];
    if (!oldest) return;
    setLoadingMore(true);
    try {
      const page = await api<LogEvent[]>(`/api/logs/events?${filter}&before=${encodeURIComponent(oldest.ts)}`);
      setOlder((cur) => [...cur, ...page]);
      if (page.length < PAGE_SIZE) setExhausted(true);
    } catch (e) { toast.show(e instanceof ApiError ? e.message : "读取更早的日志失败"); }
    finally { setLoadingMore(false); }
  };

  return (
    <div class="settings-form">
      <SectionHead title="诊断" actions={
        <>
          <button class="btn" type="button" onClick={() => void first.reload()}>刷新</button>
          <button class="btn btn-danger" type="button" disabled={busy} onClick={async () => {
            if (await confirmDialog({ title: "清空诊断日志？", message: "已轮转的旧日志文件不受影响。", confirmText: "清空", danger: true }))
              void run(() => api("/api/logs/events", { method: "DELETE" }), "日志已清空", () => first.reload());
          }}>清空</button>
        </>
      } />

      <div class="log-filters">
        <div class="chips" role="group" aria-label="按级别筛选">
          {LEVEL_FILTERS.map((item) => (
            <button key={item.value || "all"} class="chip" type="button" aria-current={level === item.value ? "true" : undefined} onClick={() => setLevel(item.value)}>
              {item.value ? <span class={`dot dot-${item.value === "ERROR" ? "bad" : "warn"}`} aria-hidden="true" /> : null}{item.label}
            </button>
          ))}
        </div>
        <input class="log-search" type="search" value={query} placeholder="片名、站点、错误……" aria-label="搜索日志" onInput={(e) => {
          const v = (e.target as HTMLInputElement).value;
          setQuery(v); window.clearTimeout(debounce.current); debounce.current = window.setTimeout(() => setAppliedQuery(v.trim()), 300);
        }} />
        <label class="log-collapse"><input type="checkbox" checked={collapse} onChange={(e) => setCollapse((e.target as HTMLInputElement).checked)} />折叠重复事件</label>
      </div>

      {first.error && !first.data ? <div class="notice notice-bad" role="alert">日志读取失败：{first.error.message}</div> : null}
      {!first.data && !first.error ? <p class="muted">正在读取日志……</p> : null}
      {first.data && !events.length ? <div class="card empty"><strong>没有匹配的日志</strong></div> : null}
      {events.length ? (
        <div class="card log-table">
          {rows.map((row, idx) => {
            const latest = row.events[0];
            const oldest = row.events[row.events.length - 1];
            const lv = levelOf(latest);
            const grouped = row.events.length > 1;
            const expanded = open === row.key;
            const summary = grouped ? `${clock(oldest.ts).slice(0, 5)} – ${clock(latest.ts).slice(0, 5)} · ${describe(latest) || "详情见展开"}` : describe(latest);
            return (
              <div key={row.key} class="log-block">
                {idx === 0 || rows[idx - 1].day !== row.day ? <div class="log-day">{row.day}</div> : null}
                <button class="log-row" type="button" aria-expanded={expanded} onClick={() => setOpen(expanded ? null : row.key)}>
                  <span class="mono log-clock">{clock(latest.ts)}</span>
                  <span class={`badge ${LEVEL_CLASS[lv]}`}>{LEVEL_TEXT[lv]}</span>
                  <span class="log-event"><span class="log-event-name">{eventLabel(latest)}</span>{grouped ? <span class="log-repeat">×{row.events.length}</span> : null}</span>
                  <span class="log-summary">{summary}</span>
                  <span class="log-toggle" aria-hidden="true">{expanded ? "▾" : "▸"}</span>
                </button>
                {expanded ? (
                  <div class="log-detail">
                    {grouped ? row.events.map((ev, pos) => (
                      <div key={`${ev.ts}-${pos}`} class="log-detail-row"><span class="mono muted">{clock(ev.ts)}</span><span>{describe(ev) || eventLabel(ev)}</span></div>
                    )) : (
                      <dl class="log-fields">
                        <div><dt>事件</dt><dd class="mono">{latest.event}</dd></div>
                        {detailFields(latest).map(([k, v]) => <div key={k}><dt>{k}</dt><dd>{v}</dd></div>)}
                      </dl>
                    )}
                  </div>
                ) : null}
              </div>
            );
          })}
          <div class="log-foot">
            <span class="muted">已显示最近 {events.length} 条{collapse && rows.length < events.length ? `（折叠后 ${rows.length} 行）` : ""}</span>
            {exhausted ? <span class="muted">没有更早的日志了</span> : <button class="btn btn-small" type="button" disabled={loadingMore} onClick={() => void loadMore()}>{loadingMore ? "读取中…" : `加载更早的 ${PAGE_SIZE} 条`}</button>}
          </div>
        </div>
      ) : null}
    </div>
  );
}
