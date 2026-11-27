import type { RunSummary, TaskState } from "../api/types.ts";
import { formatMoney, formatSpend } from "../format.ts";

const NOTED: TaskState[] = ["blocked", "failed", "running", "verifying"];

/** "2 of 3 tasks accepted", then the states that need a look: "2 of 4 tasks accepted · 1 blocked". */
export function taskLine(summary: RunSummary): string | null {
  const total = Object.values(summary.tasks).reduce((sum, count) => sum + count, 0);
  if (total === 0) return null;
  const noun = total === 1 ? "task" : "tasks";
  const others = NOTED.filter((state) => summary.tasks[state] > 0).map(
    (state) => `${summary.tasks[state]} ${state}`,
  );
  return [`${summary.tasks.accepted} of ${total} ${noun} accepted`, ...others].join(" · ");
}

/** "$0.0792 of $1.00": settled spend against the run's budget. */
export function spendLine(summary: RunSummary, budget: string): string {
  return `${formatSpend(summary.settled_usd)} of ${formatMoney(budget)}`;
}

/** The share of the budget settled, from 0 to 1. */
export function spentShare(summary: RunSummary, budget: string): number {
  const ceiling = Number(budget);
  const spent = Number(summary.settled_usd);
  if (!(ceiling > 0) || !Number.isFinite(spent)) return 0;
  return Math.min(1, Math.max(0, spent / ceiling));
}
