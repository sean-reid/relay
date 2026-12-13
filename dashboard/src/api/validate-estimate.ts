import { count, list, MalformedError, obj, strings, type Obj } from "./shape.ts";
import type { EstimateSource, RunEstimate, TaskEstimate } from "./types.ts";

const USD = /^\d{1,15}\.\d{2,12}$/;
const WHAT = "an estimate";

function amount(record: Obj, key: string, nullable: boolean): void {
  const value = record[key];
  if (nullable && value === null) return;
  if (typeof value !== "string" || !USD.test(value)) throw new MalformedError(WHAT);
}

function taskEstimate(value: unknown): TaskEstimate {
  const record = obj(value, WHAT);
  strings(record, ["id"], WHAT);
  count(record, "history", WHAT);
  amount(record, "budget_usd", false);
  amount(record, "low_usd", true);
  amount(record, "high_usd", true);
  const chance = record["pass_chance"];
  if (chance !== null && (typeof chance !== "number" || !(chance >= 0 && chance <= 1))) {
    throw new MalformedError(WHAT);
  }
  return record as unknown as TaskEstimate;
}

function source(value: unknown): EstimateSource | null {
  if (value === null) return null;
  const record = obj(value, WHAT);
  strings(record, ["model", "wording_version", "asked_at"], WHAT);
  return record as unknown as EstimateSource;
}

export function runEstimate(value: unknown): RunEstimate {
  const record = obj(value, WHAT);
  strings(record, ["as_of"], WHAT);
  count(record, "min_history", WHAT);
  count(record, "runs_read", WHAT);
  const note = record["advice_note"];
  if (note !== null && typeof note !== "string") throw new MalformedError(WHAT);
  return {
    min_history: record["min_history"],
    runs_read: record["runs_read"],
    as_of: record["as_of"],
    advice: source(record["advice"]),
    advice_note: note,
    tasks: list(record["tasks"], WHAT).map(taskEstimate),
  } as RunEstimate;
}

/** The run's estimate, or null when the API sent none or sent one this page cannot read. */
export function lenientRunEstimate(value: unknown): RunEstimate | null {
  if (value === undefined || value === null) return null;
  try {
    return runEstimate(value);
  } catch (error) {
    if (!(error instanceof MalformedError)) throw error;
    console.warn("ignoring an estimate the API sent in an unknown shape");
    return null;
  }
}
