import type { RunItem } from "../api/types.ts";
import { formatMoney, relativeTime, shortId } from "../format.ts";
import { failureLine, groupOf } from "./group.ts";
import { overspent, spendLine, spentShare, taskLine } from "./summary.ts";

export interface CardText {
  meta: string;
  /** Null when there is no summary, or it has no tasks yet. */
  counts: string | null;
  money: string;
  when: string;
  /** Null when nothing holds the run up and it did not lately fail. */
  blocker: string | null;
  /** Percent of the budget settled and whether it is past it; null without a summary. */
  bar: { percent: number; over: boolean } | null;
}

/** What a run's card says, from its record and its summary if it has one. */
export function cardText(item: RunItem, now: number): CardText {
  const { run, summary } = item;
  const finished = groupOf(run.state) === "finished";
  return {
    meta: `${run.repository} · ${run.target_branch} · ${shortId(run.run_id)}`,
    counts: summary === null ? null : taskLine(summary),
    money:
      summary === null
        ? `${formatMoney(run.budget_total_usd)} run budget`
        : spendLine(summary, run.budget_total_usd),
    when: finished
      ? `updated ${relativeTime(run.updated_at, now)}`
      : `deadline ${relativeTime(run.deadline_at, now)}`,
    blocker: failureLine(run, now) ?? (summary?.blocker ? summary.blocker : null),
    bar:
      summary === null
        ? null
        : {
            percent: Math.round(spentShare(summary, run.budget_total_usd) * 100),
            over: overspent(summary, run.budget_total_usd),
          },
  };
}
