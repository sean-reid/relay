import type { RunItem } from "../api/types.ts";
import { formatMoney, relativeTime, shortId, sumUsd } from "../format.ts";
import { failureLine, groupOf } from "./group.ts";
import { spentSentence } from "./plain.ts";
import { busyTasks, overspent, spendLine, spentShare, taskLine } from "./summary.ts";

export interface CardText {
  meta: string;
  /** Null when there is no summary, or it has no tasks yet. */
  counts: string | null;
  money: string;
  when: string;
  /** Null when nothing holds the run up and it did not lately fail. */
  blocker: string | null;
  /** Percent of the budget spent and whether it is past it; null without a summary. */
  bar: { percent: number; over: boolean } | null;
}

/** What a run's card says, from its record and its summary if it has one. */
export function cardText(item: RunItem, now: number): CardText {
  const { run, summary } = item;
  const finished = groupOf(run.state) === "finished";
  const live = finished ? undefined : item.live;
  const spent = summary === null ? null : sumUsd([summary.settled_usd, live?.spent_usd ?? "0"]);
  // The run page's sentence, where the card has the page's figure: the API read the running
  // attempts, or none is under way.
  const asPage =
    !finished &&
    summary !== null &&
    (live !== undefined || (run.state === "running" && busyTasks(summary) === 0));
  return {
    meta: `${run.repository} · ${run.target_branch} · ${shortId(run.run_id)}`,
    counts: summary === null ? null : taskLine(summary),
    money:
      spent === null
        ? `${formatMoney(run.budget_total_usd)} run budget`
        : asPage
          ? spentSentence([spent], run.budget_total_usd, {
              bound: live?.stale === true ? "at least " : "",
            })
          : spendLine(spent, run.budget_total_usd),
    when: finished
      ? `updated ${relativeTime(run.updated_at, now)}`
      : `deadline ${relativeTime(run.deadline_at, now)}`,
    blocker: failureLine(run, now) ?? (summary?.blocker ? summary.blocker : null),
    bar:
      spent === null
        ? null
        : {
            percent: Math.round(spentShare(spent, run.budget_total_usd) * 100),
            over: overspent(spent, run.budget_total_usd),
          },
  };
}
