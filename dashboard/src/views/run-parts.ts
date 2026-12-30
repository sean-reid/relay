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
import { runPath } from "../router.ts";
import { copyOpenButton } from "./attempt-copy.ts";
import { pill } from "./chrome.ts";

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
  return `${check.check_id} ${words(check.outcome)}${reused ? ` (${reused[0]})` : ""}`;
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

function attemptLines(attempt: AttemptRecord, blocker: string, after: Child[]): Child[] {
  const lines: Child[] = [];
  const evidence = attempt.evidence;
  const who = attemptWho(attempt);
  lines.push(
    h(
      "li",
      { class: "kv-row" },
      h("span", {}, who.join(" · ")),
      h("span", {}, words(attempt.state)),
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
  lines.push(...after);
  return lines;
}

/** What sets a task apart in its run: where it was carried from, and where it sits in a split. */
export interface TaskContext {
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
}

function carriedLines(task: RunTask, carry: RunCarry | null): Child[] {
  const origin = originOf(task, carry);
  if (origin === null) return [];
  return [
    h(
      "p",
      { class: "m origin", "data-key": `carried:${task.id}` },
      "Carried from run ",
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
    pill(words(state), TASK_TONES[state] ?? "idle"),
    originOf(task, context.carry ?? null) !== null && pill("carried", "info"),
    reopenedReason(task, context.carry ?? null) !== null && pill("reopened", "warn"),
    context.joins != null && pill("joined", "good"),
  ].filter((item): item is HTMLElement => item !== false);
}

export function blockerText(record: TaskRecord): string {
  return `${record.state === "ready" ? "Waiting" : "Blocked"}: ${record.blocker}`;
}

export function taskCard(
  task: RunTask,
  asked: Child = null,
  pool: RunEscalation | null = null,
  context: TaskContext = {},
): HTMLElement {
  const estimate = context.estimate ?? null;
  const figures = estimate?.tasks.find((item) => item.id === task.id);
  const latest = task.attempts.at(-1);
  const passed = latest?.checks.filter((check) => check.outcome === "passed").length ?? 0;
  const subs = context.subs ?? [];
  const plan = planText(task, subs.length);
  const reopened = reopenedReason(task, context.carry ?? null);
  const carried = originOf(task, context.carry ?? null) !== null;
  return h(
    "article",
    { class: "card" },
    h(
      "div",
      { class: "row" },
      h("h3", { class: "t" }, task.id),
      h("div", { class: "pills" }, ...badges(task, context)),
    ),
    h(
      "p",
      { class: "m" },
      [
        task.kind.replaceAll("_", " "),
        tierText(task, pool),
        task.depends_on.length > 0 ? `after ${task.depends_on.join(", ")}` : null,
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
    reopened !== null && h("p", { class: "m reopened" }, `Reopened: ${reopened}`),
    context.joins != null &&
      h("p", { class: "m" }, `Its commit is what ${context.joins} was accepted with.`),
    plan !== null && h("p", { class: "m plan" }, plan),
    task.record?.joined_by !== undefined &&
      h("p", { class: "m" }, `Joined by ${task.record.joined_by}.`),
    task.record !== null &&
      task.record.blocker !== "" &&
      h("p", { class: "blocker" }, blockerText(task.record)),
    task.attempts.length > 0 &&
      h(
        "ul",
        { class: "kv" },
        ...task.attempts.flatMap((attempt) =>
          attemptLines(attempt, task.record?.blocker ?? "", [
            ...(context.output?.(attempt) ?? []),
            context.runId === undefined ? null : copyOpenButton(context.runId, task.id, attempt),
          ]),
        ),
      ),
    latest !== undefined &&
      latest.checks.length > 0 &&
      h(
        "p",
        { class: "m checks" },
        `Checks: ${latest.checks.map((check) => `${check.check_id} ${words(check.outcome)}`).join(", ")}`,
        h("span", { class: "count" }, `${passed} of ${task.checks.length}`),
      ),
    task.attempts.length === 0 &&
      !carried &&
      subs.length === 0 &&
      h("p", { class: "m" }, "No attempt has started."),
    asked,
    context.hints,
    subs.length > 0 && h("div", { class: "subs" }, ...subs),
  );
}

export function candidateCard(candidate: Candidate): HTMLElement {
  const moved = candidate.head !== candidate.base_commit;
  const text = moved
    ? `${candidate.integrated.length} integrated on ${shortId(candidate.base_commit)}`
    : candidate.integrated.length > 0
      ? "The integrated work changed nothing."
      : "Nothing integrated yet.";
  return h(
    "div",
    { class: "card" },
    h("div", { class: "row" }, h("span", { class: "mono" }, `head ${shortId(candidate.head)}`)),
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
