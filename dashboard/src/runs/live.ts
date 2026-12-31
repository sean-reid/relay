import type { LiveAttempt, RunTask } from "../api/types.ts";
import { formatMoney } from "../format.ts";
import { stepWord } from "./words.ts";

/** A silence or a single call this long is said outright. */
export const QUIET_MS = 3 * 60_000;

export function span(ms: number): string {
  const seconds = Math.max(0, Math.floor(ms / 1000));
  if (seconds < 60) return `${seconds} s`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes} min`;
  const rest = minutes % 60;
  return rest === 0 ? `${Math.floor(minutes / 60)} h` : `${Math.floor(minutes / 60)} h ${rest} min`;
}

function callText(entry: LiveAttempt, now: number): string {
  if (entry.last_request_at === null) return "no model call yet";
  const since = now - Date.parse(entry.last_request_at);
  if (entry.calling) {
    return since < QUIET_MS
      ? "model call in progress"
      : `one model call running for ${span(since)}`;
  }
  return since < QUIET_MS
    ? `last model call ${span(since)} ago`
    : `no model call for ${span(since)}`;
}

/** The one line under a task with an attempt under way, or null when there is nothing to say. */
export function liveLine(
  task: RunTask,
  entries: readonly LiveAttempt[],
  now: number,
): string | null {
  const latest = task.attempts.at(-1);
  if (latest?.state === "submitted" && task.record?.state === "verifying")
    return "Waiting on checks.";
  const entry = entries.find((item) => item.task_id === task.id);
  if (entry === undefined || entry.attempt !== latest?.number) return null;
  if (entry.stale) return `No update for ${span(now - Date.parse(entry.at))}.`;
  return [
    stepWord(entry.step),
    span(now - Date.parse(entry.started_at)),
    callText(entry, now),
    `${formatMoney(entry.spent_usd)} so far`,
  ].join(" · ");
}
