import type {
  AttemptRecord,
  Candidate,
  CheckRecord,
  RunCarry,
  RunEscalation,
  RunEstimate,
  RunEvent,
  RunTask,
  TaskRecord,
} from "../api/types.ts";
import { h, type Child } from "../dom.ts";
import { formatAttemptCost, formatClock, formatCount, formatMoney, shortId } from "../format.ts";
import { originOf, planText, reopenedReason } from "../runs/carry.ts";
import { attemptEscalation, tierText } from "../runs/escalation.ts";
import { taskEstimateText } from "../runs/estimate.ts";
import type { Tone } from "../runs/group.ts";
import { reviewFindings, reviewText, CHANGE_LEVEL } from "../runs/review.ts";
import { attemptWord, checkWord, moreWords, NOTHING_MORE, taskWord } from "../runs/words.ts";
import { runPath } from "../router.ts";
import { copyOpenButton } from "./attempt-copy.ts";
import { pill } from "./chrome.ts";
import { folds, type Fold } from "./fold.ts";
import type { LiveActivity } from "../runs/live.ts";

const TASK_TONES: Record<string, Tone> = {
  accepted: "good",
  failed: "bad",
  blocked: "warn",
  running: "info",
  verifying: "info",
  splitting: "info",
  ready: "info",
  pending: "idle",
  cancelled: "idle",
};

export function safeHttpsUrl(value: string | null): string | null {
  if (value === null) return null;
  try {
    const url = new URL(value);
    return url.protocol === "https:" ? url.href : null;
  } catch {
    return null;
  }
}

const REUSED = /^reused from attempt [^:]+/;

/** A combined check as one phrase, saying which attempt it was taken from when it was not run again. */
export function checkText(check: CheckRecord): string {
  const reused = REUSED.exec(check.detail);
  return `${check.check_id} ${checkWord(check.outcome)}${reused ? ` (${reused[0]})` : ""}`;
}

function words(text: string): string {
  return text.replaceAll("_", " ");
}

function withoutCategory(text: string, category: string | null): string {
  const prefix = category === null ? "" : `${category}: `;
  return (prefix !== "" && text.startsWith(prefix) ? text.slice(prefix.length) : text).trim();
}

/** Whether an attempt's detail only says again what its task's blocker says. */
export function repeatsBlocker(attempt: AttemptRecord, blocker: string): boolean {
  if (blocker.trim() === "" || attempt.detail === "") return false;
  const category = attempt.failure_category;
  return withoutCategory(attempt.detail, category) === withoutCategory(blocker, category);
}

/** The attempt's heading parts; the policy shows only for an attempt escalated above rung 0. */
export function attemptWho(attempt: AttemptRecord): string[] {
  const evidence = attempt.evidence;
  const rung = attemptEscalation(attempt);
  return [`Attempt ${attempt.number}`, rung, evidence?.model, evidence?.effort].filter(
    (part): part is string => typeof part === "string" && part !== "",
  );
}

function attemptLines(attempt: AttemptRecord, blocker: string): Child[] {
  const lines: Child[] = [];
  const evidence = attempt.evidence;
  const who = attemptWho(attempt);
  lines.push(
    h(
      "li",
      { class: "kv-row" },
      h("span", {}, who.join(" · ")),
      h("span", {}, attemptWord(attempt.state)),
    ),
  );
  if (evidence && evidence.input_tokens !== null && evidence.output_tokens !== null) {
    const parts = [
      evidence.turns === null ? null : `${formatCount(evidence.turns)} turns`,
      evidence.requests === null ? null : `${formatCount(evidence.requests)} requests`,
      `${formatCount(evidence.input_tokens)} in / ${formatCount(evidence.output_tokens)} out`,
    ].filter((part): part is string => part !== null);
    lines.push(
      h(
        "li",
        { class: "kv-row" },
        h("span", {}, parts.join(" · ")),
        evidence.ledger_usd !== null && h("span", {}, formatAttemptCost(evidence.ledger_usd)),
      ),
    );
  }
  if (attempt.review != null) {
    lines.push(
      h(
        "li",
        { class: "m", "data-key": `review:${attempt.attempt_id}` },
        reviewText(attempt.review),
      ),
    );
    for (const finding of reviewFindings(attempt.review)) {
      lines.push(h("li", { class: "m wrap" }, finding));
    }
  }
  if (attempt.failure_category !== null || attempt.detail !== "") {
    const detail = repeatsBlocker(attempt, blocker) ? "" : attempt.detail;
    const why = [attempt.failure_category, detail].filter((part) => part !== null && part !== "");
    lines.push(h("li", { class: "m" }, why.join(": ")));
  }
  return lines;
}

/** What sets a task apart in its run: where it was carried from, and where it sits in a split. */
export interface TaskContext {
  /** Where what only matters for debugging goes. */
  fold: Fold;
  carry?: RunCarry | null;
  estimate?: RunEstimate | null;
  /** The sub-task cards under a task that split. */
  subs?: HTMLElement[];
  /** The task whose plan this task is a sub-task of, when that task was joined by this one. */
  joins?: string | null;
  /** The run the task belongs to, which a copied command names. */
  runId?: string;
  /** The task's hints and the box that gives it another. */
  hints?: Child;
  /** What an attempt's failed checks wrote, listed under the attempt. */
  output?: (attempt: AttemptRecord) => Child[];
  /** What the task's running attempt is doing. */
  live?: string | null;
  /** What that attempt has changed and last done. */
  activity?: LiveActivity | null;
}

/** Two one-line rows and a fold, so a poll that changes the words moves nothing below them. */
function activityBlock(task: RunTask, activity: LiveActivity, fold: Fold): HTMLElement {
  const items = [...activity.paths, ...activity.calls];
  return h(
    "div",
    { "data-key": `activity:${task.id}` },
    ...activity.rows.map((row) => h("p", { class: "m one" }, row)),
    fold(
      `activity:${task.id}`,
      moreWords(task.id),
      items.length > 0
        ? h("ul", { class: "kv" }, ...items.map((item) => h("li", { class: "m" }, item)))
        : h("p", { class: "m" }, NOTHING_MORE),
    ),
  );
}

function carriedLines(task: RunTask, carry: RunCarry | null): Child[] {
  const origin = originOf(task, carry);
  if (origin === null) return [];
  return [
    h(
      "p",
      { class: "m origin", "data-key": `carried:${task.id}` },
      "Reused from run ",
      h("a", { href: runPath(origin.run_id), "data-link": true }, shortId(origin.run_id)),
      `, attempt ${origin.attempt_id}`,
    ),
    origin.spent_usd !== null &&
      h("p", { class: "m" }, `${formatMoney(origin.spent_usd)} was spent there, not counted here.`),
  ];
}

function badges(task: RunTask, context: TaskContext): HTMLElement[] {
  const state = task.record?.state ?? "not started";
  return [
    pill(taskWord(state), TASK_TONES[state] ?? "idle"),
    originOf(task, context.carry ?? null) !== null && pill("reused", "info"),
    reopenedReason(task, context.carry ?? null) !== null && pill("run again", "warn"),
    context.joins != null && pill("joined", "good"),
  ].filter((item): item is HTMLElement => item !== false);
}

export function blockerText(record: TaskRecord): string {
  return `${record.state === "ready" ? "Waiting" : "Blocked"}: ${record.blocker}`;
}

/** Whether a task's first attempt is still ahead of it. */
function unstarted(task: RunTask): boolean {
  const state = task.record?.state ?? "pending";
  return state === "pending" || (state === "ready" && task.attempts.length === 0);
}

const checkList = (checks: readonly CheckRecord[]): string =>
  checks.map((check) => `${check.check_id} ${checkWord(check.outcome)}`).join(", ");

/** The latest attempt's checks as a count, naming only the ones that did not pass. */
function checksLine(task: RunTask): string | null {
  const checks = task.attempts.at(-1)?.checks ?? [];
  if (checks.length === 0) return null;
  const passed = checks.filter((check) => check.outcome === "passed").length;
  const total = Math.max(task.checks.length, checks.length);
  const count = `${passed} of ${total} ${total === 1 ? "check" : "checks"} passed`;
  const rest = checks.filter((check) => check.outcome !== "passed");
  return rest.length === 0 ? `${count}.` : `${count}: ${checkList(rest)}.`;
}

/** What the owner acts on for one attempt: its failed checks' output and the command that opens it. */
function actions(
  task: RunTask,
  attempt: AttemptRecord,
  context: TaskContext,
): { shown: Child[]; folded: Child[] } {
  const output = context.output?.(attempt) ?? [];
  const copy = context.runId === undefined ? null : copyOpenButton(context.runId, task.id, attempt);
  const passed = attempt.state === "accepted";
  const shown = [...output, passed ? null : copy].filter(Boolean);
  return {
    shown:
      shown.length === 0
        ? []
        : [
            h("li", { class: "m" }, `Attempt ${attempt.number} ${attemptWord(attempt.state)}`),
            ...shown,
          ],
    folded: passed ? [copy] : [],
  };
}

function internals(
  task: RunTask,
  pool: RunEscalation | null,
  context: TaskContext,
  folded: Child[][],
): Child[] {
  const estimate = context.estimate ?? null;
  const figures = estimate?.tasks.find((item) => item.id === task.id);
  const latest = task.attempts.at(-1)?.checks ?? [];
  const after = task.depends_on.join(", ");
  return [
    h(
      "p",
      { class: "m" },
      [
        task.kind.replaceAll("_", " "),
        tierText(task, pool),
        after !== "" ? `after ${after}` : null,
        task.change === true ? CHANGE_LEVEL : null,
      ]
        .filter((part): part is string => part !== null)
        .join(" · "),
    ),
    estimate !== null &&
      figures !== undefined &&
      h(
        "p",
        { class: "m", "data-key": `estimate:${task.id}` },
        taskEstimateText(figures, estimate),
      ),
    ...carriedLines(task, context.carry ?? null),
    context.joins != null &&
      h("p", { class: "m" }, `Its commit is what ${context.joins} was accepted with.`),
    task.record?.joined_by !== undefined &&
      h("p", { class: "m" }, `Joined by ${task.record.joined_by}.`),
    task.attempts.length > 0 &&
      h(
        "ul",
        { class: "kv" },
        ...task.attempts.flatMap((attempt, index) => [
          ...attemptLines(attempt, task.record?.blocker ?? ""),
          ...(folded[index] ?? []),
        ]),
      ),
    latest.length > 0 && h("p", { class: "m" }, `Checks: ${checkList(latest)}`),
  ];
}

export function taskCard(
  task: RunTask,
  asked: Child = null,
  pool: RunEscalation | null = null,
  context: TaskContext = { fold: folds() },
): HTMLElement {
  const subs = context.subs ?? [];
  const plan = planText(task, subs.length);
  const reopened = reopenedReason(task, context.carry ?? null);
  const carried = originOf(task, context.carry ?? null) !== null;
  const acts = task.attempts.map((attempt) => actions(task, attempt, context));
  const shown = acts.flatMap((each) => each.shown);
  const checks = checksLine(task);
  const after = task.depends_on.join(", ");
  return h(
    "article",
    { class: "card" },
    h(
      "div",
      { class: "row" },
      h("h3", { class: "t" }, task.id),
      h("div", { class: "pills" }, ...badges(task, context)),
    ),
    context.live != null &&
      h("p", { class: "m wrap", "data-key": `live:${task.id}` }, context.live),
    context.activity != null && activityBlock(task, context.activity, context.fold),
    after !== "" && unstarted(task) && h("p", { class: "m" }, `Starts after ${after}.`),
    carried && h("p", { class: "m" }, "Reused from an earlier run."),
    reopened !== null && h("p", { class: "m reopened" }, `Run again: ${reopened}`),
    plan !== null && h("p", { class: "m plan" }, plan),
    task.record !== null &&
      task.record.blocker !== "" &&
      h("p", { class: "blocker" }, blockerText(task.record)),
    checks !== null && h("p", { class: "m" }, checks),
    shown.length > 0 && h("ul", { class: "kv" }, ...shown),
    task.attempts.length === 0 &&
      !carried &&
      subs.length === 0 &&
      h("p", { class: "m" }, "No attempt has started."),
    asked,
    context.hints,
    context.fold(
      `task:${task.id}`,
      task.id,
      ...internals(
        task,
        pool,
        context,
        acts.map((each) => each.folded),
      ),
    ),
    subs.length > 0 && h("div", { class: "subs" }, ...subs),
  );
}

export function candidateCard(candidate: Candidate): HTMLElement {
  const moved = candidate.head !== candidate.base_commit;
  const text = moved
    ? `${candidate.integrated.length} added on top of ${shortId(candidate.base_commit)}`
    : candidate.integrated.length > 0
      ? "The finished work changed nothing."
      : "Nothing added yet.";
  return h(
    "div",
    { class: "card" },
    h(
      "div",
      { class: "row" },
      h("span", { class: "mono" }, `latest commit ${shortId(candidate.head)}`),
    ),
    h("p", { class: "m" }, text),
    candidate.checks.length > 0 &&
      h("p", { class: "m" }, `Combined checks: ${candidate.checks.map(checkText).join(", ")}`),
  );
}

export function history(events: readonly RunEvent[], now: number): HTMLElement {
  const ordered = [...events].reverse();
  return h(
    "ol",
    { class: "timeline card" },
    ...ordered.map((event) => {
      const scope =
        event.entity === "run"
          ? ""
          : `${event.task_id ?? ""}${event.attempt_id ? ` ${event.attempt_id}` : ""}: `;
      return h(
        "li",
        {},
        h("b", {}, `${scope}${words(event.new_state)}`),
        ` · ${event.rationale}`,
        h("span", { class: "m block" }, `${formatClock(event.at, now)} ${event.actor.kind}`),
      );
    }),
  );
}
