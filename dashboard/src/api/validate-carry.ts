import { list, MalformedError, obj, strings, type Obj } from "./shape.ts";
import type { RunCarry, SplitSummary, TaskOrigin } from "./types.ts";

export const MONEY = /^\d{1,15}(\.\d{1,12})?$/;

function origin(value: unknown): TaskOrigin {
  const record = obj(value, "a carried task");
  strings(record, ["run_id", "task_id", "attempt_id"], "a carried task");
  return record as unknown as TaskOrigin;
}

function carry(value: unknown): RunCarry {
  const record = obj(value, "a carry record");
  strings(record, ["from_run"], "a carry record");
  if (typeof record["merge_untried"] !== "boolean") throw new MalformedError("a carry record");
  for (const item of list(record["carried"], "a carry record")) {
    const each = obj(item, "a carry record");
    strings(each, ["id", "from_run", "from_task", "attempt"], "a carry record");
    const spent = each["spent_usd"];
    if (spent !== null && (typeof spent !== "string" || !MONEY.test(spent))) {
      throw new MalformedError("a carry record");
    }
  }
  for (const item of list(record["reopened"], "a carry record")) {
    strings(obj(item, "a carry record"), ["id", "reason"], "a carry record");
  }
  return record as unknown as RunCarry;
}

function plan(value: unknown): SplitSummary {
  const record = obj(value, "a split plan");
  strings(record, ["summary"], "a split plan");
  const tasks = list(record["tasks"], "a split plan");
  if (!tasks.every((id) => typeof id === "string")) throw new MalformedError("a split plan");
  return record as unknown as SplitSummary;
}

export function lenient<T>(
  value: unknown,
  read: (value: unknown) => T,
  what: string,
): T | undefined {
  if (value === undefined || value === null) return undefined;
  try {
    return read(value);
  } catch (error) {
    if (!(error instanceof MalformedError)) throw error;
    console.warn(`ignoring ${what} the API sent in an unknown shape`);
    return undefined;
  }
}

/** The run's carry block, or null when the API sent none or sent one this page cannot read. */
export function lenientCarry(value: unknown): RunCarry | null {
  return lenient(value, carry, "a run's carry record") ?? null;
}

/** Drops from a task and its record what describes a carry or a split this page cannot read. */
export function lenientSplitFields(task: Obj): void {
  const found = lenient(task["plan"], plan, "a task's split plan");
  if (found === undefined) delete task["plan"];
  else task["plan"] = found;
  const record = task["record"];
  if (typeof record !== "object" || record === null) return;
  const held = record as Obj;
  const carried = lenient(held["carried"], origin, "where a task was carried from");
  if (carried === undefined) delete held["carried"];
  else held["carried"] = carried;
  if (typeof held["joined_by"] !== "string") delete held["joined_by"];
}
