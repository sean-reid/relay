import type { AttemptRecord, CheckRecord, RunDetail, RunEvent, RunTask } from "../api/types.ts";

import { checkWord } from "./words.ts";

const DETAIL_LIMIT = 200;

function firstLine(text: string): string {
  const line = text.trim().split("\n")[0] ?? "";
  return line.length <= DETAIL_LIMIT ? line : `${line.slice(0, DETAIL_LIMIT - 3).trimEnd()}...`;
}

function failedCheck(checks: readonly CheckRecord[]): CheckRecord | undefined {
  return checks.find((check) => check.outcome !== "passed" && check.outcome !== "not_run");
}

function checkPhrase(check: CheckRecord, where: string): string {
  const reason = firstLine(check.detail);
  const tail = reason === "" ? "" : `: ${reason}`;
  return `${check.check_id} ${checkWord(check.outcome)} ${where}${tail}`;
}

function taskReason(task: RunTask, latest: AttemptRecord | undefined): string {
  return firstLine(task.record?.blocker || latest?.detail || "");
}

function inState(tasks: readonly RunTask[], state: string): RunTask[] {
  return tasks.filter((task) => task.record?.state === state);
}

/** One line on why a run failed or ended incomplete; null when the run holds no reason. */
export function whatHappened(detail: RunDetail, events: readonly RunEvent[]): string | null {
  const { state } = detail.run;
  if (state !== "failed" && state !== "incomplete") return null;
  const stuck = [...inState(detail.tasks, "failed"), ...inState(detail.tasks, "blocked")];
  for (const task of stuck) {
    const check = failedCheck(task.attempts.at(-1)?.checks ?? []);
    if (check !== undefined) return checkPhrase(check, `in task ${task.id}`);
  }
  const combined = failedCheck(detail.candidate?.checks ?? []);
  if (combined !== undefined) return checkPhrase(combined, "on the combined result");
  for (const task of stuck) {
    const reason = taskReason(task, task.attempts.at(-1));
    if (reason !== "") return `task ${task.id} ${task.record?.state ?? "failed"}: ${reason}`;
  }
  const ended = events.findLast((event) => event.entity === "run" && event.new_state === state);
  return firstLine(ended?.rationale ?? "") || null;
}
