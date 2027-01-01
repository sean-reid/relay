import type { RunDetail, RunTask } from "../api/types.ts";
import { formatMoney, maxUsd, sumUsd } from "../format.ts";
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
const PUBLISHING: Record<PublishView["kind"], string> = {
  none: "The work is done.",
  ready: "The work is done and waits for you to publish it.",
  pending: "The pull request is being opened, so nothing is needed from you.",
  failed: "Publishing failed and needs you to try again.",
  opened: "The work is done.",
};

const ended = ({ run }: RunDetail): boolean => groupOf(run.state) === "finished";

const WORKING = ["running", "verifying"];

function pausedLine(detail: RunDetail, asking: boolean): string {
  const resuming = detail.control?.pending === true && detail.control.wanted === "running";
  if (resuming) {
    return asking
      ? "This run is about to resume, and it needs your answer."
      : "This run is about to resume, so nothing is needed from you.";
  }
  return asking
    ? "This run is paused and has a question, so it needs your answer and a resume."
    : "This run is paused until you resume it.";
}

/** A run that has not ended, is not paused and is not publishing. */
function liveLine(detail: RunDetail, asking: boolean, held: boolean): string {
  const { state } = detail.run;
  const working = WORKING.includes(state);
  if (detail.control_damaged) return "This run is held until its last request can be read.";
  if (held) {
    return asking
      ? "Everything is paused, and this run also needs your answer."
      : "This run starts no new work while everything is paused.";
  }
  if (asking) {
    return working
      ? "This run is still working, and it needs your answer."
      : "This run is waiting for your answer.";
  }
  if (state === "running") return "This run is working and needs nothing from you.";
  if (state === "verifying") return "This run is checking the work and needs nothing from you.";
  if (state === "needs_input") return "This run is waiting to carry on.";
  if (["draft", "preflight", "ready", "queued"].includes(state)) {
    const begun = detail.tasks.some((task) => task.attempts.length > 0);
    return `This run is waiting to ${begun ? "carry on" : "start"} and needs nothing from you.`;
  }
  return `This run is ${state.replaceAll("_", " ")}.`;
}

/** Where the run stands and what it needs from the owner. `held` is the hold on every run. */
export function stateLine(detail: RunDetail, view: PublishView, held: boolean): string {
  const { state } = detail.run;
  if (ended(detail)) {
    if (view.kind === "opened") {
      return "This run has ended, and a pull request of it may need your attention.";
    }
    if (state === "completed_with_pr") {
      return detail.pull_request === null
        ? "This run is done."
        : "This run is done, and its pull request is yours to review.";
    }
    return ENDED_LINES[state] ?? "This run has ended.";
  }
  const asking = detail.questions.some((question) => question.state === "pending");
  if (state === "paused") return pausedLine(detail, asking);
  if (state === "publishing") return PUBLISHING[view.kind];
  return liveLine(detail, asking, held);
}

const UNDER_WAY = ["claimed", "running"];

/** Each attempt once: what its own record says it cost, or, while it is under way, the larger of
 * that and what the worker last said, since its record holds no cost until it ends. `stale` when a
 * counted figure has stopped being updated. */
function attemptSpend({ tasks, live }: RunDetail): { costs: string[]; stale: boolean } {
  let stale = false;
  const costs = tasks.flatMap((task) =>
    task.attempts.map((attempt) => {
      const recorded = attempt.evidence?.ledger_usd ?? "0";
      if (!UNDER_WAY.includes(attempt.state)) return recorded;
      const said = live.find(
        (entry) => entry.task_id === task.id && entry.attempt === attempt.number,
      );
      const heard = said?.spent_usd ?? "0";
      if (said?.stale === true && maxUsd(heard, recorded) === heard) stale = true;
      return maxUsd(recorded, heard);
    }),
  );
  return { costs, stale };
}

/** The spend sentence of the run page and of a running run's card. */
export function spentSentence(
  costs: readonly string[],
  budget: string,
  { bound = "", ended = false }: { bound?: "" | "at least " | "up to "; ended?: boolean } = {},
): string {
  const spent = formatMoney(sumUsd(costs));
  const soFar = ended ? "" : " so far";
  return `Spent ${bound}${spent} of the ${formatMoney(budget)} budget${soFar}.`;
}

/** Settled spend, what attempts under way have spent, and the try at breaking the result. */
export function spentLine(detail: RunDetail): string {
  const { costs, stale } = attemptSpend(detail);
  const breaker = detail.breaker;
  const short = stale || detail.breaker_damaged;
  return spentSentence([...costs, breaker?.spent_usd ?? "0"], detail.run.budget_total_usd, {
    bound: short ? "at least " : breaker?.spent_up_to ? "up to " : "",
    ended: ended(detail),
  });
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
  if (!WORKING.includes(detail.run.state)) return "Nothing is being worked on right now.";
  const busy = detail.tasks.filter((task) => WORKING.includes(stateOf(task)));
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
