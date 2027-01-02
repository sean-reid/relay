import { count, MalformedError, obj, strings } from "./shape.ts";
import type { LiveAttempt, LiveCall, LiveDiff } from "./types.ts";

const STEPS = ["working", "planning", "reviewing"];

function liveAttempt(value: unknown): LiveAttempt {
  const what = "a live status";
  const record = obj(value, what);
  strings(record, ["task_id", "step", "started_at", "at", "spent_usd"], what);
  count(record, "attempt", what);
  const last = record["last_request_at"];
  if (
    !STEPS.includes(record["step"] as string) ||
    (last !== null && typeof last !== "string") ||
    typeof record["calling"] !== "boolean" ||
    typeof record["stale"] !== "boolean"
  ) {
    throw new MalformedError(what);
  }
  const { diff, calls, ...status } = record;
  return {
    ...(status as unknown as LiveAttempt),
    ...(readable(diff, liveDiff) ? { diff } : {}),
    ...(readable(calls, liveCalls) ? { calls } : {}),
  };
}

/** Whether `value` is there in a shape the page knows. One that is not is left out alone. */
function readable<T>(value: unknown, read: (value: unknown) => T): value is T {
  if (value === undefined) return false;
  try {
    read(value);
    return true;
  } catch (error) {
    if (!(error instanceof MalformedError)) throw error;
    console.warn("ignoring part of a live status the API sent in an unknown shape");
    return false;
  }
}

function liveDiff(value: unknown): LiveDiff {
  const what = "a diffstat";
  const record = obj(value, what);
  for (const field of ["files", "added", "removed"]) count(record, field, what);
  const paths = record["paths"];
  if (!Array.isArray(paths)) throw new MalformedError(what);
  for (const item of paths as unknown[]) {
    const entry = obj(item, what);
    strings(entry, ["path"], what);
    for (const field of ["added", "removed"]) {
      if (entry[field] !== null) count(entry, field, what);
    }
  }
  return record as unknown as LiveDiff;
}

function liveCalls(value: unknown): LiveCall[] {
  const what = "a list of tool calls";
  if (!Array.isArray(value)) throw new MalformedError(what);
  for (const item of value as unknown[]) strings(obj(item, what), ["kind", "text"], what);
  return value as LiveCall[];
}

/** The running attempts' statuses, leaving out any the page cannot read. */
export function lenientLive(value: unknown): LiveAttempt[] {
  if (value === undefined) return [];
  if (!Array.isArray(value)) {
    console.warn("ignoring a live status list in an unknown shape");
    return [];
  }
  const found: LiveAttempt[] = [];
  for (const item of value as unknown[]) {
    try {
      found.push(liveAttempt(item));
    } catch (error) {
      if (!(error instanceof MalformedError)) throw error;
      console.warn("ignoring a live status the API sent in an unknown shape");
    }
  }
  return found;
}
