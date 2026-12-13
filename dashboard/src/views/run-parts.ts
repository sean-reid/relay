import type {
  AttemptRecord,
  Candidate,
  CheckRecord,
  RunEscalation,
  RunEstimate,
  RunEvent,
  RunTask,
} from "../api/types.ts";
import { h, type Child } from "../dom.ts";
import { formatClock, formatCount, formatMoney, shortId } from "../format.ts";
import { attemptEscalation, tierText } from "../runs/escalation.ts";
import { taskEstimateText } from "../runs/estimate.ts";
import type { Tone } from "../runs/group.ts";
import { pill } from "./chrome.ts";

const TASK_TONES: Record<string, Tone> = {
  accepted: "good",
  failed: "bad",
  blocked: "warn",
  running: "info",
  verifying: "info",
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

function attemptLines(attempt: AttemptRecord, blocker: string): Child[] {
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
        evidence.ledger_usd !== null && h("span", {}, formatMoney(evidence.ledger_usd)),
      ),
    );
  }
  if (attempt.failure_category !== null || attempt.detail !== "") {
    const detail = repeatsBlocker(attempt, blocker) ? "" : attempt.detail;
    const why = [attempt.failure_category, detail].filter((part) => part !== null && part !== "");
    lines.push(h("li", { class: "m" }, why.join(": ")));
  }
  return lines;
}

export function taskCard(
  task: RunTask,
  asked: Child = null,
  pool: RunEscalation | null = null,
  estimate: RunEstimate | null = null,
): HTMLElement {
  const figures = estimate?.tasks.find((item) => item.id === task.id);
  const state = task.record?.state ?? "not started";
  const latest = task.attempts.at(-1);
  const passed = latest?.checks.filter((check) => check.outcome === "passed").length ?? 0;
  return h(
    "article",
    { class: "card" },
    h(
      "div",
      { class: "row" },
      h("h3", { class: "t" }, task.id),
      pill(words(state), TASK_TONES[state] ?? "idle"),
    ),
    h(
      "p",
      { class: "m" },
      [
        task.kind.replaceAll("_", " "),
        tierText(task, pool),
        task.depends_on.length > 0 ? `after ${task.depends_on.join(", ")}` : null,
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
    task.record !== null &&
      task.record.blocker !== "" &&
      h("p", { class: "blocker" }, `Blocked: ${task.record.blocker}`),
    task.attempts.length > 0 &&
      h(
        "ul",
        { class: "kv" },
        ...task.attempts.flatMap((attempt) => attemptLines(attempt, task.record?.blocker ?? "")),
      ),
    latest !== undefined &&
      latest.checks.length > 0 &&
      h(
        "p",
        { class: "m checks" },
        `Checks: ${latest.checks.map((check) => `${check.check_id} ${words(check.outcome)}`).join(", ")}`,
        h("span", { class: "count" }, `${passed} of ${task.checks.length}`),
      ),
    task.attempts.length === 0 && h("p", { class: "m" }, "No attempt has started."),
    asked,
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
