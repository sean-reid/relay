import { ApiError } from "../api/client.ts";
import type { Hint, RunTask } from "../api/types.ts";
import { relativeTime } from "../format.ts";
import { answerLength } from "../questions/state.ts";

export const MAX_HINT = 1000;
export const NEAR_LIMIT = 900;
export const HINT_NOTE =
  "A running attempt does not see it. The hint goes into the task's next attempt, once.";

const OPEN = new Set(["pending", "ready", "running", "verifying", "blocked"]);
const ENDED_RUNS = new Set(["merged", "completed_with_pr", "incomplete", "failed", "cancelled"]);

export interface HintDraft {
  text: string;
  sending: boolean;
  error: unknown;
}

export const emptyDraft = (): HintDraft => ({ text: "", sending: false, error: null });

/** Whether a hint to the task still reaches an attempt: it has not finished and its run goes on. */
export function takesHints(task: RunTask, runState: string): boolean {
  if (ENDED_RUNS.has(runState)) return false;
  const state = task.record?.state;
  return state === undefined || OPEN.has(state);
}

export type Verdict = "empty" | "ok" | "long";

export function verdict(text: string): Verdict {
  if (text.trim() === "") return "empty";
  return answerLength(text.trim()) > MAX_HINT ? "long" : "ok";
}

export function canSend(text: string): boolean {
  return verdict(text) === "ok";
}

/** The character count, shown only near the limit. */
export function countLine(text: string): string | null {
  const length = answerLength(text.trim());
  if (length < NEAR_LIMIT) return null;
  const used = `${length.toLocaleString("en-US")} of ${MAX_HINT.toLocaleString("en-US")}`;
  return length > MAX_HINT ? `${used}, ${length - MAX_HINT} too many` : used;
}

const ATTEMPT_NUMBER = /-(\d+)$/;

/** Whether the hint reached an attempt, and when. A hint that never did says why not. */
export function deliveryLine(hint: Hint, open: boolean, now: number): string {
  if (hint.delivered_to !== null && hint.delivered_at !== null) {
    const number = ATTEMPT_NUMBER.exec(hint.delivered_to)?.[1];
    const where = number === undefined ? hint.delivered_to : `attempt ${number}`;
    return `Delivered to ${where} ${relativeTime(hint.delivered_at, now)}`;
  }
  return open
    ? "Not delivered yet. It goes into the next attempt."
    : "Never delivered. The task finished before another attempt started.";
}

/** The refusal the API gave, in its words, when it is one the owner can act on. */
export function refusalOf(error: unknown): string | null {
  if (error instanceof ApiError && (error.status === 409 || error.status === 422)) {
    return error.message;
  }
  return null;
}
