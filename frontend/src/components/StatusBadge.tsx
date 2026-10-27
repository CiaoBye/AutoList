import { ISSUE_LABELS, STATUS_LABELS, UPGRADE_ISSUES } from "../status";
import type { FilmIssue, FilmStatus } from "../types";

/** 以状态为 key：状态变了就换一个新徽标，进场动效随之重播（见 motion.css 的徽标翻面与盖章）。 */
export function StatusBadge({ status }: { status: FilmStatus }) {
  return <span key={status} class={`badge st-${status}`}>{STATUS_LABELS[status]}</span>;
}

export function IssueBadges({ issues }: { issues: FilmIssue[] }) {
  if (!issues.length) return null;
  return (
    <>
      {issues.map((issue) => (
        <span key={issue} class={`badge ${UPGRADE_ISSUES.includes(issue) ? "st-upgrade" : "st-issue"}`}>
          {ISSUE_LABELS[issue]}
        </span>
      ))}
    </>
  );
}
