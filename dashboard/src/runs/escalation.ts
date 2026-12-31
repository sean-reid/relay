import type { AttemptRecord, RunEscalation, RunTask } from "../api/types.ts";
import { formatMoney } from "../format.ts";

/** "moved up to top-code@1" for an attempt above the task's own policy; null otherwise. */
export function attemptEscalation(attempt: AttemptRecord): string | null {
  if (!attempt.rung) return null;
  return attempt.route_policy ? `moved up to ${attempt.route_policy}` : "stronger model";
}

/** The policy a task moved to: the one its latest rung 1 attempt ran under, else the run's target. */
export function escalatedTo(task: RunTask, pool: RunEscalation | null): string | null {
  const above = task.attempts.filter((attempt) => attempt.rung);
  const moved = above.length > 0 || task.escalation?.escalated === true;
  if (!moved) return null;
  return above.at(-1)?.route_policy ?? pool?.to ?? null;
}

/** The task's model line: its own tier, then the one it moved up to. */
export function tierText(task: RunTask, pool: RunEscalation | null): string {
  const to = escalatedTo(task, pool);
  return to === null ? task.route_policy : `${task.route_policy}, moved up to ${to}`;
}

/** "Set aside for stronger models: $6.00, $3.50 used or reserved, $2.50 free. ..." */
export function poolText(pool: RunEscalation): string {
  const needs = `Moving another task up needs ${formatMoney(pool.task_budget_usd)}.`;
  const aside = `Set aside for stronger models: ${formatMoney(pool.pool_usd)}`;
  if (pool.committed_usd === null || pool.free_usd === null) {
    return `${aside}. How much of it is used cannot be read. ${needs}`;
  }
  const over = pool.over_committed ? ", more than was set aside" : "";
  return `${aside}, ${formatMoney(pool.committed_usd)} used or reserved${over}, ${formatMoney(pool.free_usd)} free. ${needs}`;
}
