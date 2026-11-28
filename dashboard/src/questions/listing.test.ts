import { describe, expect, it } from "vitest";
import type { Question, QuestionPage, WaitingQuestion } from "../api/types.ts";
import { listAll } from "./listing.ts";

function waiting(run: string, id: string): WaitingQuestion {
  return {
    question: { run_id: run, question_id: id } as Question,
    run: { run_id: run, project_id: "p", state: "needs_input" },
  };
}

function pages(...all: Partial<QuestionPage>[]): (cursor: string | null) => Promise<QuestionPage> {
  return (cursor) => {
    const index = cursor === null ? 0 : Number(cursor);
    const page = all[index] ?? { next: null };
    return Promise.resolve({ items: [], damaged: [], next: null, ...page });
  };
}

describe("listAll", () => {
  it("follows next through a page with no items", async () => {
    const found = await listAll(
      pages(
        { items: [waiting("r1", "a-1-1")], next: "1" },
        { items: [], next: "2" },
        { items: [waiting("r2", "b-1-1")], next: null },
      ),
    );
    expect(found.found.map((item) => item.question.question_id)).toEqual(["a-1-1", "b-1-1"]);
    expect(found.more).toBe(false);
  });

  it("lists a question that shows on two pages once", async () => {
    const found = await listAll(
      pages(
        { items: [waiting("r1", "a-1-1"), waiting("r1", "a-1-2")], next: "1" },
        { items: [waiting("r1", "a-1-2"), waiting("r1", "a-1-3")], next: null },
      ),
    );
    expect(found.found.map((item) => item.question.question_id)).toEqual([
      "a-1-1",
      "a-1-2",
      "a-1-3",
    ]);
  });

  it("keeps the same question id of two runs apart, and counts an unreadable one once", async () => {
    const damaged = { run_id: "r1", question_id: "x-1-1" };
    const found = await listAll(
      pages(
        { items: [waiting("r1", "a-1-1"), waiting("r2", "a-1-1")], damaged: [damaged], next: "1" },
        { damaged: [damaged], next: null },
      ),
    );
    expect(found.found).toHaveLength(2);
    expect(found.lost).toEqual([damaged]);
  });

  it("stops at the page limit and says more remain", async () => {
    const endless = (cursor: string | null): Promise<QuestionPage> =>
      Promise.resolve({
        items: [waiting("r", `q-${cursor ?? "0"}-1`)],
        damaged: [],
        next: String(Number(cursor ?? "0") + 1),
      });
    const found = await listAll(endless, 3);
    expect(found.found).toHaveLength(3);
    expect(found.more).toBe(true);
  });
});
