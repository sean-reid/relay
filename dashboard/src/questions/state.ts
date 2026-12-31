import { ApiError } from "../api/client.ts";
import type { DamagedQuestion, Question } from "../api/types.ts";
import { formatClock, shortId } from "../format.ts";

export const MAX_ANSWER = 2000;
export const NEAR_LIMIT = 1800;
export const STOP = "Stop this task";
export const LEGACY_DROP = "Drop the task";
export const CANCEL_RUN = "Cancel the run";
const BADGE_CAP = 9;
/** A count past the cap, for when pages remain unread and none held a question. */
export const MANY = BADGE_CAP + 1;

const KIND_LABELS: Record<string, string> = {
  conflict: "Conflicting instructions",
  scope: "Scope question",
  dependency: "Dependency question",
  budget: "Budget question",
  stuck: "Task is stuck",
  other: "Question",
};

export function kindLabel(kind: string): string {
  return KIND_LABELS[kind] ?? "Question";
}

/** The key a question has in the list: ids repeat across runs. */
export function questionKey(question: Pick<Question, "run_id" | "question_id">): string {
  return `${question.run_id}/${question.question_id}`;
}

/** The fragment that points at a question's card on the Questions screen. */
export function questionAnchor(question: Pick<Question, "run_id" | "question_id">): string {
  return `question-${question.run_id}-${question.question_id}`;
}

/** Characters as the API counts them: code points, not UTF-16 units. */
export function answerLength(text: string): number {
  return Array.from(text).length;
}

export type Verdict = "empty" | "ok" | "long";

export function verdict(text: string): Verdict {
  if (text.trim() === "") return "empty";
  return answerLength(text) > MAX_ANSWER ? "long" : "ok";
}

export function canSend(text: string): boolean {
  return verdict(text) === "ok";
}

/** The character count, shown only near the limit. */
export function countLine(text: string): string | null {
  const length = answerLength(text);
  if (length < NEAR_LIMIT) return null;
  const used = `${length.toLocaleString("en-US")} of ${MAX_ANSWER.toLocaleString("en-US")}`;
  return length > MAX_ANSWER ? `${used}, ${length - MAX_ANSWER} too many` : used;
}

/** What a typed answer is sent as: the stop label when it is that apart from case and surrounding whitespace, else the text as typed. */
export function typedAnswer(text: string): string {
  return text.trim().toLowerCase() === STOP.toLowerCase() ? STOP : text;
}

/** Whether sending `text` fails the task: exactly the stop choice, or on the controller's question the label it carried before. */
export function dropsTask(question: Pick<Question, "asked_by">, text: string): boolean {
  return text === STOP || (question.asked_by === "controller" && text === LEGACY_DROP);
}

/** Whether sending `text` cancels the run: only on the controller's question that offers to. */
export function cancelsRun(
  question: Pick<Question, "asked_by" | "choices">,
  text: string,
): boolean {
  if (question.asked_by !== "controller" || !question.choices.includes(CANCEL_RUN)) return false;
  return dropsTask(question, text) || text.trim().toLowerCase() === CANCEL_RUN.toLowerCase();
}

export const CANCEL_WARNING = "Sending this cancels the run when it is next worked.";

export function dropWarning(taskId: string): string {
  return `Sending this fails the task ${taskId} when the run is next worked.`;
}

/** The number on the tab: nothing for none, "9+" past nine. */
export function badgeLabel(count: number | null): string | null {
  if (count === null || count <= 0) return null;
  return count > BADGE_CAP ? `${BADGE_CAP}+` : String(count);
}

export function badgeSpeech(count: number | null): string {
  if (count === null || count <= 0) return "";
  return count > BADGE_CAP ? ", more than nine waiting" : `, ${count} waiting`;
}

export function waitingLine(count: number): string {
  return count === 1 ? "1 question waiting" : `${count} questions waiting`;
}

/** The one line for questions the API could not read, with the runs they belong to. */
export function damagedLine(damaged: readonly DamagedQuestion[]): string | null {
  if (damaged.length === 0) return null;
  const runs = [...new Set(damaged.map((item) => shortId(item.run_id)))];
  const shown = runs.slice(0, 3).join(", ");
  const more = runs.length > 3 ? ` and ${runs.length - 3} more` : "";
  const noun = damaged.length === 1 ? "question" : "questions";
  const where = runs.length === 1 ? "run" : "runs";
  return `${damaged.length} ${noun} could not be read, on ${where} ${shown}${more}.`;
}

export type CardState =
  | { kind: "open" }
  | { kind: "sending" }
  | { kind: "sent"; drops: boolean; cancels?: boolean }
  | { kind: "failed"; error: unknown };

export type MovedReason = "answered" | "changed" | "damaged";

export type CardEvent =
  | { type: "send" }
  | { type: "sent"; drops: boolean; cancels?: boolean }
  | { type: "failed"; error: unknown }
  | { type: "moved"; reason: MovedReason };

/** What a card does next. A card that is sending ignores a second send, and a sent card stays sent. */
export function step(state: CardState, event: CardEvent): CardState {
  switch (state.kind) {
    case "open":
    case "failed":
      return event.type === "send" ? { kind: "sending" } : state;
    case "sending":
      switch (event.type) {
        case "sent":
          return event.cancels === true
            ? { kind: "sent", drops: event.drops, cancels: true }
            : { kind: "sent", drops: event.drops };
        case "failed":
          return { kind: "failed", error: event.error };
        case "moved":
          return { kind: "open" };
        case "send":
          return state;
      }
      return state;
    case "sent":
      return state;
  }
}

const MOVED_CODES: Record<string, MovedReason> = {
  already_answered: "answered",
  stale_version: "changed",
  damaged_question: "damaged",
};

/** Why an answer could not be taken because the question is no longer as this page read it. */
export function movedReason(error: unknown): MovedReason | null {
  if (!(error instanceof ApiError) || error.kind !== "conflict" || error.code === null) return null;
  return MOVED_CODES[error.code] ?? null;
}

const MOVED_WORDS: Record<MovedReason, string> = {
  answered: "That question was already answered.",
  changed: "That question changed.",
  damaged: "That question could not be read, so it cannot be answered here.",
};

/** What the owner is told after a send found the question moved, and whether the list reloaded. */
export function movedLine(reason: MovedReason, reloaded: boolean): string {
  const tail = reloaded ? "The list was reloaded." : "The list could not be reloaded yet.";
  return `${MOVED_WORDS[reason]} ${tail}`;
}

/** Orders list responses: one that began before a newer one was applied is dropped. */
export class Sequence {
  private issued = 0;
  private applied = 0;
  private shown = 0;

  begin(): number {
    this.issued += 1;
    return this.issued;
  }

  /** Whether a response that began at `number` is older than one already applied or fenced off. */
  stale(number: number): boolean {
    return number <= this.applied;
  }

  /** Marks `number` applied, or refuses it when it is stale. */
  accept(number: number): boolean {
    if (this.stale(number)) return false;
    this.applied = number;
    this.shown = number;
    return true;
  }

  /** Whether a response that began after `number` has been applied, so its list is on screen. */
  overtaken(number: number): boolean {
    return this.shown > number;
  }

  /** Drops every response that has begun and not yet been applied. */
  fence(): void {
    this.applied = this.issued;
  }
}

/** The words for assistive technology when a card moves, or null when nothing changed. */
export function announcement(before: CardState, after: CardState): string | null {
  if (before.kind === after.kind) return null;
  switch (after.kind) {
    case "sending":
      return "Sending your answer.";
    case "sent":
      return sentLine(after.drops, after.cancels);
    case "failed": {
      const reason = after.error instanceof Error ? after.error.message : "";
      return `The answer was not sent. ${reason}`.trim();
    }
    case "open":
      return null;
  }
}

/** The sentence a sent card shows. */
export function sentLine(drops: boolean, cancels = false): string {
  if (cancels) return "Answer recorded. The run will be cancelled when it is next worked.";
  return drops
    ? "Answer recorded. The task will be failed when the run is next worked."
    : "Answer recorded. The run continues when the controller next works it.";
}

/** The line that says which choice is taken when the owner does not answer, and when. */
export function defaultLine(choice: string, at: string, now: number): string {
  return `If unanswered, "${choice}" is taken at ${formatClock(at, now)}.`;
}
