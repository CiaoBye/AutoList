import type { ComponentChildren } from "preact";
import { excludedReasons, excludedSentence, formatTime } from "../format";
import type { FilmDetail } from "../types";
import { ReleaseFacts, ReleaseTitle } from "./CandidateRow";
type Excluded = FilmDetail["excluded_candidates"][number];
export function ExcludedPanel({ summary, count, candidates, nextSearchAt, busy, onRelease, identity, onFixIdentity, identityHref, children }: {
  summary: FilmDetail["excluded_summary"]; count: number; candidates: Excluded[]; nextSearchAt: string | null | undefined; busy: boolean;
  onRelease: (candidate: Excluded) => void; identity?: FilmDetail["identity_flag"]; onFixIdentity?: (tmdbId: number) => void; identityHref?: string; children?: ComponentChildren;
}) {
  return (
    <div class="excluded-panel">
      <div class="excluded-head">
        <div class="excluded-text">
          <span title={excludedReasons(summary) || undefined}>{excludedSentence(summary, count)}</span>
          {nextSearchAt ? <small class="muted">下次自动寻片 {formatTime(nextSearchAt)}</small> : null}
        </div>
        {children ? <span class="actions">{children}</span> : null}
      </div>
      {identity ? (
        <div class="identity-flag" role="status">
          <strong>TMDB 识别可能有误</strong><span>{identity.reason}</span>
          {identity.suggested ? <span>TMDB 反查：《{identity.suggested.title}》{identity.suggested.year ? `（${identity.suggested.year}）` : ""}</span> : null}
          <span class="actions">
            {identity.suggested && onFixIdentity ? <button class="btn btn-small" type="button" disabled={busy} onClick={() => onFixIdentity(identity.suggested!.tmdb_id)}>改用这部</button> : null}
            {identityHref ? <a class="btn btn-small" href={identityHref}>核对识别</a> : null}
          </span>
        </div>
      ) : null}
      {candidates.length ? (
        <details class="excluded-release">
          <summary title="确实是这部影片、只是不符合入馆标准时，可以手动放行并选定">人工放行（{candidates.length}）</summary>
          <div class="excluded-release-list">
            {candidates.map((c) => (
              <div key={c.id} class="candidate">
                <div class="candidate-row">
                  <div class="candidate-main">
                    <span class="candidate-head"><ReleaseTitle className="candidate-name" title={c.title} url={c.detail_url} /></span>
                    <span class="candidate-meta">
                      <ReleaseFacts siteName={c.site_name} size={c.size} seeders={c.seeders} publishDate={c.publish_date} />
                      {c.hit_and_run ? <span class="tag tag-hr" title="存在 H&R 保种要求，下载后需达标方可撤种">HR</span> : null}
                      {c.exclusion_reason ? <span class="candidate-reason">{c.exclusion_reason}</span> : null}
                    </span>
                  </div>
                  <button class="btn btn-small" type="button" disabled={busy || !c.context_available} title={c.context_available ? undefined : "候选已过期，请重新寻片"} onClick={() => onRelease(c)}>
                    {c.context_available ? "放行并选定" : "已过期"}
                  </button>
                </div>
              </div>
            ))}
          </div>
        </details>
      ) : null}
    </div>
  );
}
