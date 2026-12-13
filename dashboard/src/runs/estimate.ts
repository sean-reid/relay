import type { RunEstimate, TaskEstimate } from "../api/types.ts";
import { formatMoney } from "../format.ts";

/** "80% chance of passing" for a task the routing service was asked about; null otherwise. */
export function chanceText(task: TaskEstimate): string | null {
  return task.pass_chance === null
    ? null
    : `${Math.round(task.pass_chance * 100)}% chance of passing`;
}

/** "likely $0.20 to $0.50 of $1.00 budget", or why there is no range. */
export function rangeText(task: TaskEstimate, estimate: RunEstimate): string {
  if (task.low_usd === null || task.high_usd === null) {
    return `no cost history (${task.history.toString()} of ${estimate.min_history.toString()} past tasks)`;
  }
  return `likely ${formatMoney(task.low_usd)} to ${formatMoney(task.high_usd)} of ${formatMoney(task.budget_usd)} budget`;
}

/** The task's line: its chance of passing, then its cost range. */
export function taskEstimateText(task: TaskEstimate, estimate: RunEstimate): string {
  return [chanceText(task), rangeText(task, estimate)]
    .filter((part): part is string => part !== null)
    .join(" · ");
}

/** Where the chances came from, or why there are none; null when none were asked for. */
export function sourceText(estimate: RunEstimate): string | null {
  const { advice, advice_note: note } = estimate;
  if (advice !== null) {
    return `Chances of passing are estimates from ${advice.model} (wording version ${advice.wording_version}), asked ${advice.asked_at.slice(0, 10)}. They are not measured.`;
  }
  return note === null ? null : `No chance of passing: ${note}.`;
}
