import { Hash, Users } from "lucide-react";

import type { MemberSummary } from "../types";

/** Members of the campus, the last Member ID in use and the next one (decision D-030). Shown even before the page is
 * unlocked: counts only, no personal data. */
export function MemberSummaryBar({ summary }: { summary: MemberSummary | null }) {
  const show = (n: number | null | undefined) => (n === null || n === undefined ? "—" : String(n).padStart(2, "0"));
  return (
    <dl className="stat-row member-summary" aria-label="Member counter">
      <div>
        <dt>
          <Users className="icon" aria-hidden="true" /> Total members
        </dt>
        <dd>{summary ? summary.total_members : "…"}</dd>
      </div>
      <div>
        <dt>
          <Hash className="icon" aria-hidden="true" /> Last used ID
        </dt>
        <dd>{summary ? show(summary.last_used_id) : "…"}</dd>
      </div>
      <div>
        <dt>
          <Hash className="icon" aria-hidden="true" /> Next ID
        </dt>
        <dd>{summary ? show(summary.next_id) : "…"}</dd>
      </div>
    </dl>
  );
}
