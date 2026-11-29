import { describe, expect, it } from "vitest";
import type { Question, QuestionPage, WaitingQuestion } from "../api/types.ts";
import { ApiError } from "../api/client.ts";
import { listAll, listNotes, reading, tabCount, type Listing } from "./listing.ts";
import { Sequence } from "./state.ts";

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

const NONE: Listing = { found: [], lost: [], more: false };

describe("reading", () => {
  it("is applied when it is the newest", async () => {
    const order = new Sequence();
    expect(await reading(order, () => Promise.resolve(NONE))).toEqual({
      kind: "applied",
      listing: NONE,
    });
  });

  it("is stale when a newer reading was applied first", async () => {
    const order = new Sequence();
    let release: () => void = () => undefined;
    const slow = reading(
      order,
      () =>
        new Promise<Listing>((resolve) => {
          release = () => {
            resolve(NONE);
          };
        }),
    );
    expect((await reading(order, () => Promise.resolve(NONE))).kind).toBe("applied");
    release();
    expect(await slow).toEqual({ kind: "stale", newer: true });
  });

  it("is stale when an answer fenced it off", async () => {
    const order = new Sequence();
    let release: () => void = () => undefined;
    const slow = reading(
      order,
      () =>
        new Promise<Listing>((resolve) => {
          release = () => {
            resolve(NONE);
          };
        }),
    );
    order.fence();
    release();
    expect(await slow).toEqual({ kind: "stale", newer: false });
  });

  it("says unsupported for a 404 and failed for anything else", async () => {
    const order = new Sequence();
    const missing = new ApiError("not_found", 404, "no route", "not_found");
    expect(await reading(order, () => Promise.reject(missing))).toEqual({ kind: "unsupported" });
    const down = new ApiError("server", 503, "down", "store_unavailable");
    expect(await reading(order, () => Promise.reject(down))).toEqual({
      kind: "failed",
      error: down,
    });
  });

  it("drops a failure that a newer reading has overtaken", async () => {
    const order = new Sequence();
    let fail: () => void = () => undefined;
    const older = reading(
      order,
      () =>
        new Promise<Listing>((_, reject) => {
          fail = () => {
            reject(new Error("late"));
          };
        }),
    );
    expect((await reading(order, () => Promise.resolve(NONE))).kind).toBe("applied");
    fail();
    expect(await older).toEqual({ kind: "stale", newer: true });
  });
});

describe("listNotes", () => {
  it("says nothing is waiting only when no page was left unread", () => {
    expect(listNotes(0, false, false)).toEqual({ empty: true, more: false });
    expect(listNotes(0, true, false)).toEqual({ empty: false, more: true });
    expect(listNotes(3, true, false)).toEqual({ empty: false, more: true });
    expect(listNotes(0, false, true)).toEqual({ empty: false, more: false });
  });
});

describe("tabCount", () => {
  it("counts what was found, and reads more than nine when pages remain and none held one", () => {
    expect(tabCount(NONE)).toBe(0);
    expect(tabCount({ ...NONE, more: true })).toBe(10);
    expect(tabCount({ found: [waiting("r", "a-1-1")], lost: [], more: true })).toBe(1);
  });
});
