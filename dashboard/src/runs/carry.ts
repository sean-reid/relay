import type { RunCarry, RunTask } from "../api/types.ts";

export interface Origin {
  run_id: string;
  attempt_id: string;
  /** What the earlier run settled on the task, when it spent anything. */
  spent_usd: string | null;
}

export const UNTRIED_LINE =
  "Reused work was not tried against this source when the run was prepared. It is tried when the run starts, and a task that doesn't merge runs instead.";

/** Where a task was taken over from, or null when it ran in this run. */
export function originOf(task: RunTask, carry: RunCarry | null): Origin | null {
  const from = task.record?.carried;
  if (from === undefined) return null;
  const spent = carry?.carried.find((item) => item.id === task.id)?.spent_usd ?? null;
  return { run_id: from.run_id, attempt_id: from.attempt_id, spent_usd: spent };
}

/** Why a task the earlier run had accepted runs again, in the words the carry record gives. */
export function reopenedReason(task: RunTask, carry: RunCarry | null): string | null {
  return carry?.reopened.find((item) => item.id === task.id)?.reason ?? null;
}

export interface TaskRow {
  task: RunTask;
  /** The sub-tasks of the task's accepted plan, in plan order. */
  subs: RunTask[];
}

/** The tasks as rows: each task that split carries its sub-tasks, which are not rows of their own. */
export function taskRows(tasks: readonly RunTask[]): TaskRow[] {
  const byId = new Map(tasks.map((task) => [task.id, task]));
  const nested = new Set<string>();
  const subsOf = new Map<string, RunTask[]>();
  for (const task of tasks) {
    const subs = (task.plan?.tasks ?? []).flatMap((id) => {
      const sub = byId.get(id);
      return sub === undefined || sub === task || nested.has(id) ? [] : [sub];
    });
    for (const sub of subs) nested.add(sub.id);
    subsOf.set(task.id, subs);
  }
  return tasks
    .filter((task) => !nested.has(task.id))
    .map((task) => ({ task, subs: subsOf.get(task.id) ?? [] }));
}

/** "Split into 3 tasks: reach and the state names are separate files." */
export function planText(task: RunTask, count: number): string | null {
  if (task.plan === undefined) return null;
  return `Split into ${count} ${count === 1 ? "task" : "tasks"}: ${task.plan.summary}`;
}

export const DAMAGED_LINE =
  "What this run reused from an earlier run could not be read, so earlier spend and tasks run again are not shown.";
