import { count, MalformedError, obj, strings } from "./shape.ts";
import type { LiveAttempt } from "./types.ts";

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
  return record as unknown as LiveAttempt;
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
