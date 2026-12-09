import { useState } from "preact/hooks";
import { formatSize } from "../format";
import type { Candidate } from "../types";
const RECOMMENDATION_LABELS: Record<string, string> = { preferred: "推荐", fallback: "保底", manual: "人工确认" };
type SiteOption = Candidate["site_options"][number];
const ToggleButton = ({ selected, available, busy, onClick }: { selected: boolean; available: boolean; busy: boolean; onClick: () => void }) => (
  <button class={`btn btn-small${!selected && available ? " btn-primary" : ""}`} type="button" disabled={busy || (!selected && !available)} title={!selected && !available ? "候选已过期，请重新寻片" : undefined} onClick={onClick}>
    {selected ? "取消选定" : available ? "选定" : "已过期"}
  </button>
);
const shortUntil = (v: string): string => { const m = /^\d{4}-(\d{2})-(\d{2}) (\d{2}:\d{2})/.exec(v); return m ? `${m[1]}/${m[2]} ${m[3]}` : v; };
export const ReleaseTitle = ({ title, url, className }: { title: string; url: string | null; className: string }) =>
  url ? <a class={className} href={url} target="_blank" rel="noopener noreferrer" title="在站点打开种子详情页">{title}</a> : <span class={className}>{title}</span>;
export const ReleaseFacts = ({ siteName, resolution, codec, size, seeders, publishDate }: { siteName: string | null; resolution?: string | null; codec?: string | null; size: number | null; seeders: number | null; publishDate: string | null }) => (
  <>
    <span class="tag">{siteName || "未知站点"}</span>
    {resolution ? <span class="tag">{resolution}</span> : null}
    {codec ? <span class="tag">{codec}</span> : null}
    <span class="tag">{formatSize(size)}</span>
    <span class="tag">{seeders ?? 0} 做种</span>
    {publishDate ? <span class="tag" title="站点发布日期">{publishDate}</span> : null}
  </>
);
export function CandidateRow({ candidate, onToggle, busy }: { candidate: Candidate; onToggle: (id: string) => void; busy: boolean }) {
  const [expanded, setExpanded] = useState(false);
  const selected = Boolean(candidate.in_selection);
  const best = candidate.recommendation === "preferred";
  const primary = candidate.site_options.find((o) => o.id === candidate.id);
  const others = candidate.site_options.filter((o) => o.id !== candidate.id);
  const selectedOther = others.find((o) => o.in_selection);
  const toggleId = selected ? (primary?.in_selection ? candidate.id : selectedOther?.id ?? candidate.id) : candidate.id;
  const panelId = `sites-${candidate.id}`;
  return (
    <div class={`candidate${expanded ? " is-expanded" : ""}${selected ? " is-selected" : ""}${best ? " is-best" : ""}`}>
      <div class="candidate-main">
        <span class="candidate-head">
          <span class={best ? "tag tag-best" : "tag"}>{RECOMMENDATION_LABELS[candidate.recommendation] || "候选"}</span>
          <ReleaseTitle className="candidate-name" title={candidate.title} url={candidate.detail_url} />
        </span>
        <span class="candidate-facts">
          <ReleaseFacts siteName={candidate.site_name} resolution={candidate.resolution} codec={candidate.codec} size={candidate.size} seeders={candidate.seeders} publishDate={candidate.publish_date} />
          {candidate.is_free ? <span class="tag tag-free" title={candidate.free_until ? `免费至 ${candidate.free_until}` : undefined}>免费{candidate.free_until ? ` · 至 ${shortUntil(candidate.free_until)}` : ""}</span> : null}
          {candidate.hit_and_run ? <span class="tag tag-hr" title="存在 H&R 保种要求，下载后需达标方可撤种">HR</span> : null}
          {candidate.recommendation_reason ? <span class="candidate-reason">{candidate.recommendation_reason}</span> : null}
          {others.length ? (
            <button class="candidate-more" type="button" aria-expanded={expanded} aria-controls={panelId} onClick={() => setExpanded(!expanded)}>
              {expanded ? "收起" : `另有 ${others.length} 个站点`}{selectedOther && !expanded ? `（已选定 ${selectedOther.site_name || "其他站点"}）` : ""}
            </button>
          ) : null}
        </span>
      </div>
      <ToggleButton selected={selected} available={candidate.context_available} busy={busy} onClick={() => onToggle(toggleId)} />
      {expanded ? (
        <ul class="candidate-sites" id={panelId}>
          {others.map((o: SiteOption) => (
            <li key={o.id}>
              <span class="candidate-site-text">
                <ReleaseTitle className="candidate-site-name" title={o.title} url={o.detail_url} />
                <span class="candidate-facts">
                  <ReleaseFacts siteName={o.site_name} size={o.size} seeders={o.seeders} publishDate={o.publish_date} />
                  {o.is_free ? <span class="tag tag-free">免费{o.free_until ? ` · 至 ${shortUntil(o.free_until)}` : ""}</span> : null}
                  {o.hit_and_run ? <span class="tag tag-hr" title="存在 H&R 保种要求，下载后需达标方可撤种">HR</span> : null}
                </span>
              </span>
              <ToggleButton selected={Boolean(o.in_selection)} available={o.context_available} busy={busy} onClick={() => onToggle(o.id)} />
            </li>
          ))}
        </ul>
      ) : null}
    </div>
  );
}
