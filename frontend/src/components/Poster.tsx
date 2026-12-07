import { useState } from "preact/hooks";
import { posterTone, rankDigits } from "../format";
import { ISSUE_LABELS, STATUS_BAR_COLOR, STATUS_LABELS, UPGRADE_ISSUES } from "../status";
import type { FilmIssue, FilmStatus } from "../types";

const QUIET_STATUSES: FilmStatus[] = ["in_library", "missing", "unchecked"];
const MUTED_STATUSES: FilmStatus[] = ["missing", "unchecked", "unrecognized"];

export function Poster({ id, title, rank, url, status, issues = [] }: { id: number; title: string; rank?: number | null; url: string | null; status?: FilmStatus; issues?: FilmIssue[] }) {
  const [failed, setFailed] = useState(false);
  const [loaded, setLoaded] = useState(false);
  const showImage = Boolean(url) && !failed;
  const cls = ["poster", `poster-tone-${posterTone(id)}`, showImage ? "has-image" : "", loaded ? "is-loaded" : "", status && MUTED_STATUSES.includes(status) && !issues.length ? "is-muted" : ""].filter(Boolean).join(" ");
  return (
    <span class={cls}>
      {showImage ? <img src={url!} alt="" loading="lazy" decoding="async" onLoad={() => setLoaded(true)} onError={() => setFailed(true)} /> : null}
      <span class={rank ? "poster-rank rank-no" : "poster-rank"}>{rank ? rankDigits(rank) : ""}</span>
      <span class="poster-title">{title}</span>
      {status ? <PosterState key={`${status}:${issues.join(",")}`} status={status} issues={issues} /> : null}
    </span>
  );
}

function PosterState({ status, issues: allIssues }: { status: FilmStatus; issues: FilmIssue[] }) {
  const issues = allIssues.filter((i) => !UPGRADE_ISSUES.includes(i));
  if (allIssues.includes("upgrade_ready")) return <span class="poster-state poster-state-upgrade" aria-hidden="true">{ISSUE_LABELS.upgrade_ready}</span>;
  if (issues.length) return <span class="poster-state poster-state-issue" aria-hidden="true">{ISSUE_LABELS[issues[0]]}</span>;
  if (QUIET_STATUSES.includes(status)) return <span class="poster-dot" style={{ background: STATUS_BAR_COLOR[status] }} title={STATUS_LABELS[status]} aria-hidden="true" />;
  return <span class={`poster-state st-${status}`} aria-hidden="true">{STATUS_LABELS[status]}</span>;
}
