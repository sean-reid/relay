import { count, list, MalformedError, obj, page, strings, type Obj } from "./shape.ts";
import type {
  AnswerResult,
  DamagedQuestion,
  HeldOut,
  Question,
  QuestionPage,
  WaitingQuestion,
} from "./types.ts";

export function question(value: unknown): Question {
  const record = obj(value, "a question");
  strings(
    record,
    ["question_id", "run_id", "task_id", "attempt_id", "kind", "text", "asked_by", "asked_at"],
    "a question",
  );
  for (const choice of list(record["choices"], "a question")) {
    if (typeof choice !== "string") throw new MalformedError("a question");
  }
  count(record, "version", "a question");
  const state = record["state"];
  if (state !== "pending" && state !== "answered") throw new MalformedError("a question");
  for (const key of ["answer", "answered_at"]) {
    if (record[key] !== null && typeof record[key] !== "string") {
      throw new MalformedError("a question");
    }
  }
  if (record["answered_by"] !== null) {
    strings(obj(record["answered_by"], "a question"), ["kind", "id"], "a question");
  }
  for (const key of ["default_choice", "default_at"]) {
    if (record[key] !== undefined && typeof record[key] !== "string") {
      throw new MalformedError("a question");
    }
  }
  if (state === "answered" && record["answer"] === null) throw new MalformedError("a question");
  return record as unknown as Question;
}

function damagedItem(value: unknown): DamagedQuestion {
  const record = obj(value, "a damaged question");
  strings(record, ["run_id", "question_id"], "a damaged question");
  return { run_id: record["run_id"] as string, question_id: record["question_id"] as string };
}

/** The damaged list, or an empty one when the part is missing or not a list of ids. */
export function damagedList(value: unknown): DamagedQuestion[] {
  try {
    return list(value, "the damaged questions").map(damagedItem);
  } catch (error) {
    if (!(error instanceof MalformedError)) throw error;
    if (value !== undefined) console.warn("ignoring a damaged-question list in an unknown shape");
    return [];
  }
}

/** A run's questions, leaving out any the page cannot read; the part degrades, the page does not. */
export function lenientQuestions(value: unknown): Question[] {
  if (value === undefined) return [];
  if (!Array.isArray(value)) {
    console.warn("ignoring a question list in an unknown shape");
    return [];
  }
  const found: Question[] = [];
  for (const item of value as unknown[]) {
    try {
      found.push(question(item));
    } catch (error) {
      if (!(error instanceof MalformedError)) throw error;
      console.warn("ignoring a question the API sent in an unknown shape");
    }
  }
  return found;
}

function waiting(value: unknown): WaitingQuestion {
  const item = obj(value, "a waiting question");
  const run = obj(item["run"], "a waiting question");
  strings(run, ["run_id", "project_id", "state"], "a waiting question");
  const asked = question(item["question"]);
  if (asked.run_id !== run["run_id"]) throw new MalformedError("a waiting question");
  return { question: asked, run: run as unknown as WaitingQuestion["run"] };
}

function salvaged(value: unknown): DamagedQuestion | null {
  const inner =
    typeof value === "object" && value !== null ? (value as Obj)["question"] : undefined;
  try {
    return damagedItem(inner);
  } catch {
    return null;
  }
}

/** A waiting question the page cannot read is reported as damaged, not shown and not hidden. */
export function questionPage(value: unknown): QuestionPage {
  const { items, next } = page(value, "the question list");
  const found: WaitingQuestion[] = [];
  const damaged = damagedList(obj(value, "the question list")["damaged"]);
  for (const item of items) {
    try {
      found.push(waiting(item));
    } catch (error) {
      if (!(error instanceof MalformedError)) throw error;
      const lost = salvaged(item);
      if (lost !== null) damaged.push(lost);
      console.warn("a waiting question the API sent was not understood");
    }
  }
  return { items: found, next, damaged };
}

export function answerResult(value: unknown): AnswerResult {
  const body = obj(value, "an answer");
  if (typeof body["drops"] !== "boolean") throw new MalformedError("an answer");
  return { question: question(body["question"]), drops: body["drops"] };
}

export function heldOut(value: unknown): HeldOut {
  const checks = obj(obj(value, "held-out tests")["checks"], "held-out tests");
  const found = Object.create(null) as HeldOut;
  for (const [id, lines] of Object.entries(checks)) {
    const items = list(lines, "held-out tests");
    if (!items.every((line) => typeof line === "string"))
      throw new MalformedError("held-out tests");
    found[id] = items;
  }
  return found;
}
