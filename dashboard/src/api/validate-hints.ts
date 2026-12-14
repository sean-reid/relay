import { count, MalformedError, obj, strings } from "./shape.ts";
import type { Hint } from "./types.ts";

export function hint(value: unknown): Hint {
  const record = obj(value, "a hint");
  strings(record, ["hint_id", "run_id", "task_id", "text", "given_at"], "a hint");
  strings(obj(record["given_by"], "a hint"), ["kind", "id"], "a hint");
  count(record, "version", "a hint");
  const to = record["delivered_to"];
  const at = record["delivered_at"];
  if ((to === null) !== (at === null)) throw new MalformedError("a hint");
  if (to !== null && (typeof to !== "string" || typeof at !== "string")) {
    throw new MalformedError("a hint");
  }
  return record as unknown as Hint;
}

/** A run's hints, leaving out any the page cannot read; the part degrades, the page does not. */
export function lenientHints(value: unknown): Hint[] {
  if (value === undefined) return [];
  if (!Array.isArray(value)) {
    console.warn("ignoring a hint list in an unknown shape");
    return [];
  }
  const found: Hint[] = [];
  for (const item of value as unknown[]) {
    try {
      found.push(hint(item));
    } catch (error) {
      if (!(error instanceof MalformedError)) throw error;
      console.warn("ignoring a hint the API sent in an unknown shape");
    }
  }
  return found;
}

export function hintResult(value: unknown): Hint {
  return hint(obj(value, "a hint")["hint"]);
}
