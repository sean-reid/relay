import type { RunSummary, TaskState } from "../api/types.ts";
import { formatMoney } from "../format.ts";

const STATED: [TaskState[], string][] = [
  [["blocked"], "blocked"],
  [["failed"], "failed"],
  [["running"], "running"],
  [["verifying"], "verifying"],
  [["splitting"], "splitting"],
  [["pending", "ready"], "waiting"],
  [["cancelled"], "cancelled"],
];

/** "2 of 4 tasks accepted, 1 blocked, 1 waiting": the accepted count, then every other task. */
export function taskLine(summary: RunSummary): string | null {
  const total = Object.values(summary.tasks).reduce((sum, count) => sum + count, 0);
  if (total === 0) return null;
  const noun = total === 1 ? "task" : "tasks";
  const rest = STATED.map(([states, word]) => {
    const found = states.reduce((sum, state) => sum + summary.tasks[state], 0);
    return found > 0 ? `${found} ${word}` : null;
  }).filter((part) => part !== null);
  return [`${summary.tasks.accepted} of ${total} ${noun} accepted`, ...rest].join(", ");
}

/** "$0.08 of $1.00": spend against the run's budget. */
export function spendLine(spent: string, budget: string): string {
  return `${formatMoney(spent)} of ${formatMoney(budget)}`;
}

/** The share of the budget spent, from 0 to 1. */
export function spentShare(spent: string, budget: string): number {
  const ceiling = Number(budget);
  const amount = Number(spent);
  if (!(ceiling > 0) || !Number.isFinite(amount)) return 0;
  return Math.min(1, Math.max(0, amount / ceiling));
}

/** Whether the spend is past the budget. */
export function overspent(spent: string, budget: string): boolean {
  return Number(spent) > Number(budget);
}

/** How many tasks have an attempt under way. */
export function busyTasks(summary: RunSummary): number {
  const { running, verifying, splitting } = summary.tasks;
  return running + verifying + splitting;
}
