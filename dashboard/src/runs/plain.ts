import type { RunDetail, RunTask } from "../api/types.ts";
import { formatMoney, sumUsd } from "../format.ts";
import type { PublishView } from "../publish/state.ts";
import { confirmed } from "./breaker.ts";
import { groupOf } from "./group.ts";
import { taskWord } from "./words.ts";

const NAMED = 3;
const ENDED_LINES: Partial<Record<string, string>> = {
  merged: "This run is done and merged, so nothing is needed from you.",
  incomplete: "This run ended with work left undone, and nothing more happens on its own.",
  failed: "This run failed, and nothing more happens on its own.",
  cancelled: "This run was cancelled, so nothing is needed from you.",
};
const LIVE_LINES: Partial<Record<string, string>> = {
  draft: "This run is waiting to start and needs nothing from you.",
  preflight: "This run is waiting to start and needs nothing from you.",
  ready: "This run is waiting to start and needs nothing from you.",
  queued: "This run is waiting to start and needs nothing from you.",
  running: "This run is working and needs nothing from you.",
  verifying: "This run is checking the work and needs nothing from you.",
  needs_input: "This run is waiting to carry on.",
  paused: "This run is paused until you resume it.",
};
const PUBLISHING: Record<PublishView["kind"], string> = {
  none: "The work is done.",
  ready: "The work is done and waits for you to publish it.",
  pending: "The pull request is being opened, so nothing is needed from you.",
  failed: "Publishing failed and needs you to try again.",
  opened: "The work is done.",
};

const ended = ({ run }: RunDetail): boolean => groupOf(run.state) === "finished";

/** Where the run stands and what it needs from the owner. */
export function stateLine(detail: RunDetail, view: PublishView): string {
  const { state } = detail.run;
  if (state === "completed_with_pr") {
    return detail.pull_request === null
      ? "This run is done."
      : "This run is done, and its pull request is yours to review.";
  }
  if (ended(detail)) return ENDED_LINES[state] ?? "This run has ended.";
  const asking = detail.questions.some((question) => question.state === "pending");
  if (asking) {
    return state === "running" || state === "verifying"
      ? "This run is still working, and it needs your answer."
      : "This run is waiting for your answer.";
  }
  if (state === "publishing") return PUBLISHING[view.kind];
  return LIVE_LINES[state] ?? `This run is ${state.replaceAll("_", " ")}.`;
}

/** Settled spend: every finished attempt and the try at breaking the result. */
export function spentLine(detail: RunDetail): string {
  const costs = detail.tasks
    .flatMap((task) => task.attempts)
    .filter((attempt) => attempt.state !== "claimed" && attempt.state !== "running")
    .map((attempt) => attempt.evidence?.ledger_usd ?? "0");
  const breaker = detail.breaker;
  const spent = formatMoney(sumUsd([...costs, breaker?.spent_usd ?? "0"]));
  const bound = detail.breaker_damaged ? "at least " : breaker?.spent_up_to ? "up to " : "";
  const soFar = ended(detail) ? "" : " so far";
  return `Spent ${bound}${spent} of the ${formatMoney(detail.run.budget_total_usd)} budget${soFar}.`;
}

function named(ids: readonly string[]): string {
  const more = ids.length - NAMED;
  const shown = ids.slice(0, NAMED);
  if (more > 0) return `${shown.join(", ")} and ${more} more`;
  const last = shown.pop() ?? "";
  return shown.length === 0 ? last : `${shown.join(", ")} and ${last}`;
}

const stateOf = (task: RunTask): string => task.record?.state ?? "pending";

export function workingLine(detail: RunDetail): string {
  if (ended(detail)) return "Nothing is being worked on.";
  const busy = detail.tasks.filter((task) => ["running", "verifying"].includes(stateOf(task)));
  const busyIds = new Set(busy.map((task) => task.id));
  const splitting = detail.tasks.filter(
    (task) => stateOf(task) === "splitting" && !task.plan?.tasks.some((id) => busyIds.has(id)),
  );
  const ids = [...busy, ...splitting].map((task) => task.id);
  if (ids.length > 0) return `Working on ${named(ids)}.`;
  return detail.run.state === "verifying"
    ? "Checking the combined change."
    : "Nothing is being worked on right now.";
}

export function passedLine(detail: RunDetail): string {
  const total = detail.tasks.length;
  if (total === 0) return "No tasks are recorded for this run.";
  const passed = detail.tasks.filter((task) => stateOf(task) === "accepted");
  if (passed.length === 0)
    return ended(detail) ? "No task was accepted." : "Nothing has passed yet.";
  const checks = detail.candidate?.checks ?? [];
  const combined =
    passed.length === total &&
    checks.length > 0 &&
    checks.every((check) => check.outcome === "passed");
  const noun = total === 1 ? "task" : "tasks";
  const tail = combined ? ", and the combined change passed its checks" : "";
  return `${passed.length} of ${total} ${noun} accepted (${named(passed.map((task) => task.id))})${tail}.`;
}

export function restLine(detail: RunDetail): string {
  const words = ["blocked", "failed", "splitting", "waiting", "cancelled"];
  const left = detail.tasks.filter(
    (task) => !["accepted", "running", "verifying"].includes(stateOf(task)),
  );
  const parts = words.flatMap((word) => {
    const ids = left.filter((task) => taskWord(stateOf(task)) === word).map((task) => task.id);
    return ids.length === 0 ? [] : [`${ids.length} ${word} (${named(ids)})`];
  });
  const failed = detail.candidate?.checks.some(
    (check) => check.outcome !== "passed" && check.outcome !== "not_run",
  );
  if (failed === true) parts.push("the combined change did not pass its checks");
  const line = parts.join(", ");
  return line === ""
    ? "Nothing is waiting or failed."
    : `${line.charAt(0).toUpperCase()}${line.slice(1)}.`;
}

/** A break that failed twice is worth a line outside Details; null when there is none. */
export function breaksLine(detail: RunDetail): string | null {
  const count = detail.breaker?.probes.filter(confirmed).length ?? 0;
  if (count === 0) return null;
  const noun = count === 1 ? "problem" : "problems";
  return `Trying to break the result found ${count} confirmed ${noun}, listed under Details.`;
}
