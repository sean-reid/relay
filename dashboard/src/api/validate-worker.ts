import { list, MalformedError, obj, strings } from "./shape.ts";
import type { WorkerStatus } from "./types.ts";

const STATES = ["starting", "working", "asleep", "silent", "none"];
const REASONS = ["idle", "month", "owner", "damaged"];
const WHAT = "the worker's status";

export function workerStatus(value: unknown): WorkerStatus {
  const record = obj(value, WHAT);
  if (typeof record["state"] !== "string" || !STATES.includes(record["state"])) {
    throw new MalformedError(WHAT);
  }
  for (const key of ["since", "step", "wake_at", "last_seen"]) {
    if (record[key] !== null && typeof record[key] !== "string") throw new MalformedError(WHAT);
  }
  if (record["late"] !== undefined && typeof record["late"] !== "boolean") {
    throw new MalformedError(WHAT);
  }
  const reason = record["reason"];
  if (reason !== null && (typeof reason !== "string" || !REASONS.includes(reason))) {
    throw new MalformedError(WHAT);
  }
  if (record["slots"] !== undefined) {
    for (const each of list(record["slots"], WHAT)) {
      const slot = obj(each, WHAT);
      strings(slot, ["run_id", "step", "started_at"], WHAT);
      if (typeof slot["limit_seconds"] !== "number" || !(slot["limit_seconds"] > 0)) {
        throw new MalformedError(WHAT);
      }
    }
  }
  if (record["waiting"] !== undefined) {
    for (const each of list(record["waiting"], WHAT)) {
      strings(obj(each, WHAT), ["run_id", "reason", "since"], WHAT);
    }
  }
  if (record["alert"] !== null) strings(obj(record["alert"], WHAT), ["kind", "at"], WHAT);
  return record as unknown as WorkerStatus;
}
