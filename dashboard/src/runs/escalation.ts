import type { AttemptRecord, RunEscalation, RunTask } from "../api/types.ts";
import { formatMoney } from "../format.ts";

/** "escalated to top-code@1" for an attempt above the task's own policy; null otherwise. */
export function attemptEscalation(attempt: AttemptRecord): string | null {
  if (!attempt.rung) return null;
  return attempt.route_policy ? `escalated to ${attempt.route_policy}` : "escalated";
}

/** The policy a task moved to: the one its latest rung 1 attempt ran under, else the run's target. */
export function escalatedTo(task: RunTask, pool: RunEscalation | null): string | null {
  const above = task.attempts.filter((attempt) => attempt.rung);
  const moved = above.length > 0 || task.escalation?.escalated === true;
  if (!moved) return null;
  return above.at(-1)?.route_policy ?? pool?.to ?? null;
}

/** The task's tier line: its own policy, then the one it escalated to. */
export function tierText(task: RunTask, pool: RunEscalation | null): string {
  const to = escalatedTo(task, pool);
  return to === null ? task.route_policy : `${task.route_policy}, escalated to ${to}`;
}

/** "Escalation pool $6.00: $3.50 committed, $2.50 free. Another escalation needs $4.00." */
export function poolText(pool: RunEscalation): string {
  const needs = `Another escalation needs ${formatMoney(pool.task_budget_usd)}.`;
  if (pool.committed_usd === null || pool.free_usd === null) {
    return `Escalation pool ${formatMoney(pool.pool_usd)}: what it has committed cannot be read. ${needs}`;
  }
  const over = pool.over_committed ? ", over the pool" : "";
  return `Escalation pool ${formatMoney(pool.pool_usd)}: ${formatMoney(pool.committed_usd)} committed${over}, ${formatMoney(pool.free_usd)} free. ${needs}`;
}
