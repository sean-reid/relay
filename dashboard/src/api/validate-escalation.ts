import { count, MalformedError, obj, strings } from "./shape.ts";
import type { RunEscalation, TaskEscalation } from "./types.ts";

const USD = /^\d{1,15}\.\d{2,12}$/;
const MONEY = ["task_budget_usd", "pool_usd"];
const TASK_MONEY = ["rung_0_usd", "rung_1_usd"];

function money(record: Record<string, unknown>, keys: string[]): void {
  for (const key of keys) {
    const value = record[key];
    if (typeof value !== "string" || !USD.test(value)) throw new MalformedError("an escalation");
  }
}

/** The run's escalation settings and pool as the API sends them when the manifest has the block. */
export function runEscalation(value: unknown): RunEscalation {
  const record = obj(value, "an escalation");
  strings(record, ["to"], "an escalation");
  money(record, MONEY);
  count(record, "max_attempts", "an escalation");
  for (const key of ["committed_usd", "free_usd"]) {
    if (record[key] !== null && typeof record[key] !== "string") {
      throw new MalformedError("an escalation");
    }
  }
  record["over_committed"] = record["over_committed"] === true;
  record["can_escalate"] = record["can_escalate"] === true;
  return record as unknown as RunEscalation;
}

export function taskEscalation(value: unknown): TaskEscalation {
  const record = obj(value, "an escalation");
  count(record, "rung", "an escalation");
  money(record, TASK_MONEY);
  if (typeof record["escalated"] !== "boolean") throw new MalformedError("an escalation");
  const on = record["escalated_on_attempt"];
  if (on !== null) count(record, "escalated_on_attempt", "an escalation");
  return record as unknown as TaskEscalation;
}

/** The run's pool, or null when the API sent none or sent one this page cannot read. */
export function lenientRunEscalation(value: unknown): RunEscalation | null {
  if (value === undefined || value === null) return null;
  try {
    return runEscalation(value);
  } catch (error) {
    if (!(error instanceof MalformedError)) throw error;
    console.warn("ignoring an escalation pool the API sent in an unknown shape");
    return null;
  }
}

/** A task's figures, or undefined when absent or unreadable. */
export function lenientTaskEscalation(value: unknown): TaskEscalation | undefined {
  if (value === undefined || value === null) return undefined;
  try {
    return taskEscalation(value);
  } catch (error) {
    if (!(error instanceof MalformedError)) throw error;
    console.warn("ignoring a task's escalation figures the API sent in an unknown shape");
    return undefined;
  }
}
