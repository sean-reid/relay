import type { AttemptRecord, RunEscalation, RunTask } from "../api/types.ts";
import { formatMoney } from "../format.ts";

/** "escalated to top-code@1" for an attempt on rung 1 or above; null on rung 0. */
export function attemptEscalation(attempt: AttemptRecord): string | null {
  if (!attempt.rung) return null;
  return attempt.route_policy ? `escalated to ${attempt.route_policy}` : `rung ${attempt.rung}`;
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

/** "Escalation pool $8.00: $1.75 spent on rung 1, $6.25 left, $4.00 a task", from the API's figures. */
export function poolText(pool: RunEscalation): string {
  return `Escalation pool ${formatMoney(pool.pool_usd)}: ${formatMoney(pool.spent_usd)} spent on rung 1, ${formatMoney(pool.left_usd)} left, ${formatMoney(pool.task_budget_usd)} a task`;
}
