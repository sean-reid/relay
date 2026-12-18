import { describe, expect, it, vi } from "vitest";
import { MalformedError } from "./shape.ts";
import {
  answerResult,
  damagedList,
  heldOut,
  lenientQuestions,
  question,
  questionPage,
} from "./validate-questions.ts";

const PENDING = {
  question_id: "api-1-1",
  run_id: "r1",
  task_id: "api",
  attempt_id: "api-1",
  kind: "conflict",
  text: "Which wins?",
  choices: ["The check", "The brief"],
  asked_by: "worker",
  asked_at: "2026-11-27T10:00:00Z",
  state: "pending",
  answer: null,
  answered_by: null,
  answered_at: null,
  version: 0,
};

const ANSWERED = {
  ...PENDING,
  state: "answered",
  answer: "The brief",
  answered_by: { kind: "owner", id: "someone" },
  answered_at: "2026-11-27T10:05:00Z",
  version: 1,
};

const RUN = { run_id: "r1", project_id: "demo", state: "needs_input" };

describe("question", () => {
  it("accepts a pending and an answered question", () => {
    expect(question(PENDING)).toEqual(PENDING);
    expect(question(ANSWERED)).toEqual(ANSWERED);
  });

  it("keeps the default a question names and refuses one in another shape", () => {
    const waiting = { ...PENDING, default_choice: "The brief", default_at: "2026-11-27T18:00:00Z" };
    expect(question(waiting)).toEqual(waiting);
    expect(() => question({ ...waiting, default_choice: 2 })).toThrow(MalformedError);
    expect(() => question({ ...waiting, default_at: null })).toThrow(MalformedError);
  });

  it.each([
    ["a non-object", "nope"],
    ["a missing id", { ...PENDING, question_id: undefined }],
    ["a missing attempt id", { ...PENDING, attempt_id: undefined }],
    ["an attempt id that is a number", { ...PENDING, attempt_id: 4 }],
    ["choices that are not text", { ...PENDING, choices: [1] }],
    ["choices that are not a list", { ...PENDING, choices: "a" }],
    ["a negative version", { ...PENDING, version: -1 }],
    ["an unknown state", { ...PENDING, state: "closed" }],
    ["an answer that is a number", { ...ANSWERED, answer: 3 }],
    ["an answered question without its answer", { ...ANSWERED, answer: null }],
    ["an answerer without an id", { ...ANSWERED, answered_by: { kind: "owner" } }],
  ])("refuses %s", (_name, body) => {
    expect(() => question(body)).toThrow(MalformedError);
  });
});

describe("questionPage", () => {
  it("reads items, the cursor, and the damaged list", () => {
    const page = questionPage({
      items: [{ question: PENDING, run: RUN }],
      next: "c",
      damaged: [{ run_id: "r2", question_id: "x-1-1" }],
    });
    expect(page.items).toEqual([{ question: PENDING, run: RUN }]);
    expect(page.next).toBe("c");
    expect(page.damaged).toEqual([{ run_id: "r2", question_id: "x-1-1" }]);
  });

  it("refuses a body that is not a page", () => {
    expect(() => questionPage({ items: {}, next: null })).toThrow(MalformedError);
    expect(() => questionPage({ items: [], next: 3 })).toThrow(MalformedError);
    expect(() => questionPage("x")).toThrow(MalformedError);
  });

  it("treats a missing or malformed damaged list as none", () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    expect(questionPage({ items: [], next: null }).damaged).toEqual([]);
    expect(questionPage({ items: [], next: null, damaged: "x" }).damaged).toEqual([]);
    expect(questionPage({ items: [], next: null, damaged: [{ run_id: 1 }] }).damaged).toEqual([]);
    warn.mockRestore();
  });

  it("reports a waiting question it cannot read as damaged and keeps the rest", () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    const page = questionPage({
      items: [
        { question: PENDING, run: RUN },
        { question: { ...PENDING, question_id: "api-1-2", version: -1 }, run: RUN },
        { question: { ...PENDING, question_id: "api-1-3" }, run: { run_id: "other" } },
        { question: 5, run: RUN },
        "junk",
      ],
      next: null,
    });
    expect(page.items.map((item) => item.question.question_id)).toEqual(["api-1-1"]);
    expect(page.damaged).toEqual([
      { run_id: "r1", question_id: "api-1-2" },
      { run_id: "r1", question_id: "api-1-3" },
    ]);
    warn.mockRestore();
  });

  it("refuses an item whose question belongs to another run than the one beside it", () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    const page = questionPage({
      items: [{ question: PENDING, run: { ...RUN, run_id: "r9" } }],
      next: null,
    });
    expect(page.items).toEqual([]);
    expect(page.damaged).toHaveLength(1);
    warn.mockRestore();
  });
});

describe("a run's questions", () => {
  it("keeps the readable ones and drops the rest", () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    expect(lenientQuestions([PENDING, { ...PENDING, version: "x" }, ANSWERED])).toEqual([
      PENDING,
      ANSWERED,
    ]);
    expect(warn).toHaveBeenCalledTimes(1);
    warn.mockRestore();
  });

  it("is empty for a missing part and for one that is not a list", () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    expect(lenientQuestions(undefined)).toEqual([]);
    expect(warn).not.toHaveBeenCalled();
    expect(lenientQuestions({})).toEqual([]);
    expect(warn).toHaveBeenCalledTimes(1);
    warn.mockRestore();
  });

  it("reads the damaged list on its own", () => {
    expect(damagedList([{ run_id: "r", question_id: "q" }])).toEqual([
      { run_id: "r", question_id: "q" },
    ]);
    expect(damagedList(undefined)).toEqual([]);
  });
});

describe("answerResult", () => {
  it("reads the stored question and whether it drops the task", () => {
    expect(answerResult({ question: ANSWERED, drops: true })).toEqual({
      question: ANSWERED,
      drops: true,
    });
  });

  it.each([
    ["a missing drops flag", { question: ANSWERED }],
    ["a drops flag that is text", { question: ANSWERED, drops: "yes" }],
    ["a missing question", { drops: false }],
  ])("refuses %s", (_name, body) => {
    expect(() => answerResult(body)).toThrow(MalformedError);
  });
});

describe("heldOut", () => {
  it("reads the lines of each failing check", () => {
    expect(heldOut({ checks: { unit: ["case-1: expected 1"], other: [] } })).toEqual({
      unit: ["case-1: expected 1"],
      other: [],
    });
  });

  it("keeps a check named like an object property as a plain entry", () => {
    const found = heldOut(JSON.parse('{"checks": {"__proto__": ["x"]}}'));
    expect(Object.keys(found)).toEqual(["__proto__"]);
    expect(Object.getPrototypeOf(found)).toBeNull();
  });

  it.each([null, {}, { checks: [] }, { checks: { unit: "x" } }, { checks: { unit: [1] } }])(
    "refuses %j",
    (value) => {
      expect(() => heldOut(value)).toThrow(MalformedError);
    },
  );
});
