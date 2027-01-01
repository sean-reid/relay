import type { LiveAttempt, RunTask } from "../api/types.ts";
import { formatMoney } from "../format.ts";
import { changedWords, lastHeard, NO_ACTION, NOT_COUNTED, pathWords, stepWord } from "./words.ts";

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

const CHECKS_LINE = "Waiting on checks.";

/** The record about the task's latest attempt, or "checks" once that attempt is handed in. */
function current(task: RunTask, entries: readonly LiveAttempt[]): LiveAttempt | "checks" | null {
  const latest = task.attempts.at(-1);
  if (latest?.state === "submitted" && task.record?.state === "verifying") return "checks";
  const entry = entries.find((item) => item.task_id === task.id);
  return entry === undefined || entry.attempt !== latest?.number ? null : entry;
}

export interface LiveActivity {
  /** The compact rows: what has changed, then the latest thing done. */
  rows: string[];
  /** The files with the most changed lines. */
  paths: string[];
  /** The calls kept, newest first. */
  calls: string[];
}

/** What a running task has changed and last done, or null when its record says neither. */
export function liveActivity(task: RunTask, entries: readonly LiveAttempt[]): LiveActivity | null {
  const entry = current(task, entries);
  if (entry === null || entry === "checks") return null;
  const { diff, stale } = entry;
  const calls = (entry.calls ?? []).map((call) => call.text);
  if (diff === undefined && calls.length === 0) return null;
  const changed =
    diff === undefined ? NOT_COUNTED : changedWords(diff.files, diff.added, diff.removed);
  const latest = calls[0] ?? NO_ACTION;
  // A planner's or a reviewer's files are never counted.
  const rows = entry.step === "working" ? [changed, latest] : [latest];
  return {
    rows: stale ? rows.map(lastHeard) : rows,
    paths: (diff?.paths ?? []).map((each) => pathWords(each.path, each.added, each.removed)),
    calls,
  };
}

/** The one line under a task with an attempt under way, or null when there is nothing to say. */
export function liveLine(
  task: RunTask,
  entries: readonly LiveAttempt[],
  now: number,
): string | null {
  const entry = current(task, entries);
  if (entry === "checks") return CHECKS_LINE;
  if (entry === null) return null;
  if (entry.stale) return `No update for ${span(now - Date.parse(entry.at))}.`;
  return [
    stepWord(entry.step),
    span(now - Date.parse(entry.started_at)),
    callText(entry, now),
    `${formatMoney(entry.spent_usd)} so far`,
  ].join(" · ");
}
