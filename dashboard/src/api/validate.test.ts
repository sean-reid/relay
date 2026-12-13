import { describe, expect, it, vi } from "vitest";
import { budget, MalformedError, runPage } from "./validate.ts";

const BUDGET = {
  month: "2026-11",
  limit_usd: "5.00",
  settled_usd: "0.0976",
  held_usd: "0.50",
  attempts: 3,
  accepted: 2,
  by_model: [{ model: "sonnet", settled_usd: "0.0976", held_usd: "0.50", attempts: 3 }],
  by_run: [
    { run_id: "r1", project_id: "demo", settled_usd: "0.0976", held_usd: "0.50", attempts: 3 },
    { run_id: "r2", project_id: null, settled_usd: "0.00", held_usd: "0.00", attempts: 0 },
  ],
  unusable: 0,
};

describe("budget", () => {
  it("accepts the documented shape, with or without a limit", () => {
    expect(budget(BUDGET)).toEqual(BUDGET);
    expect(budget({ ...BUDGET, limit_usd: null }).limit_usd).toBeNull();
  });

  it.each([
    ["a non-object", "nope"],
    ["a month that is not YYYY-MM", { ...BUDGET, month: "2026-13" }],
    ["money that is a number", { ...BUDGET, settled_usd: 0.1 }],
    ["money with one decimal place", { ...BUDGET, held_usd: "0.5" }],
    ["a negative count", { ...BUDGET, attempts: -1 }],
    ["a fractional count", { ...BUDGET, accepted: 1.5 }],
    ["a missing unusable count", { ...BUDGET, unusable: undefined }],
    [
      "a model row without a name",
      { ...BUDGET, by_model: [{ settled_usd: "0.00", held_usd: "0.00", attempts: 1 }] },
    ],
    ["by_run that is not a list", { ...BUDGET, by_run: {} }],
    ["a limit that is not money", { ...BUDGET, limit_usd: "lots" }],
  ])("refuses %s", (_name, body) => {
    expect(() => budget(body)).toThrow(MalformedError);
  });
});

const RUN = {
  run_id: "r-12345678",
  project_id: "p",
  repository: "o/r",
  source_commit: "a".repeat(40),
  target_branch: "main",
  budget_total_usd: "1.00",
  state: "running",
  submitted_at: "2026-11-26T10:00:00Z",
  updated_at: "2026-11-26T10:00:00Z",
  deadline_at: "2026-11-26T20:00:00Z",
};

const SUMMARY = {
  run_id: "r-12345678",
  tasks: {
    pending: 0,
    ready: 0,
    running: 1,
    verifying: 0,
    blocked: 0,
    splitting: 0,
    accepted: 2,
    failed: 0,
    cancelled: 0,
  },
  attempts: 3,
  settled_usd: "0.0792",
  blocker: null,
  updated_at: "2026-11-26T10:00:00Z",
};

function pageOf(...items: unknown[]): unknown {
  return { items, next: null };
}

describe("runPage summaries", () => {
  it("keeps the ids of the damaged runs the API names", () => {
    const page = runPage({ ...(pageOf({ run: RUN, summary: null }) as object), damaged: ["r-9"] });
    expect(page.items).toHaveLength(1);
    expect(page.damaged).toEqual(["r-9"]);
  });

  it("has no damaged runs when the key is missing", () => {
    expect(runPage(pageOf({ run: RUN, summary: null })).damaged).toEqual([]);
  });

  it("drops a damaged list that is not a list of ids, with a warning, and keeps the runs", () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    const page = runPage({ ...(pageOf({ run: RUN, summary: null }) as object), damaged: [5] });
    expect(page.items).toHaveLength(1);
    expect(page.damaged).toEqual([]);
    expect(warn).toHaveBeenCalledTimes(1);
    warn.mockRestore();
  });

  it("keeps a sound summary beside its run, and a null one as null", () => {
    const page = runPage(
      pageOf({ run: RUN, summary: SUMMARY }, { run: { ...RUN, run_id: "r-2" }, summary: null }),
    );
    expect(page.items[0]?.summary?.tasks.accepted).toBe(2);
    expect(page.items[1]?.summary).toBeNull();
  });

  const refusals: [string, Record<string, unknown>][] = [
    ["a missing task state", { tasks: { ...SUMMARY.tasks, blocked: undefined } }],
    ["a fractional count", { tasks: { ...SUMMARY.tasks, running: 1.5 } }],
    ["a negative count", { tasks: { ...SUMMARY.tasks, accepted: -1 } }],
    ["a count as text", { tasks: { ...SUMMARY.tasks, accepted: "2" } }],
    ["tasks that are not an object", { tasks: [1, 2] }],
    ["negative attempts", { attempts: -1 }],
    ["fractional attempts", { attempts: 2.5 }],
    ["spend as a number", { settled_usd: 0.5 }],
    ["spend with an exponent", { settled_usd: "1e3" }],
    ["spend with a sign", { settled_usd: "-1.00" }],
    ["spend with no digits before the point", { settled_usd: ".5" }],
    ["another run's id", { run_id: "r-other" }],
    ["a blocker that is a number", { blocker: 4 }],
  ];

  it.each(refusals)("drops a summary with %s to null and warns once", (_name, change) => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    const page = runPage(pageOf({ run: RUN, summary: { ...SUMMARY, ...change } }));
    expect(page.items[0]?.run.run_id).toBe("r-12345678");
    expect(page.items[0]?.summary).toBeNull();
    expect(warn).toHaveBeenCalledTimes(1);
    warn.mockRestore();
  });

  it("drops a summary that is not an object", () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    for (const summary of ["x", 3, [], undefined]) {
      expect(runPage(pageOf({ run: RUN, summary })).items[0]?.summary).toBeNull();
    }
    warn.mockRestore();
  });

  it("renders the rest of the page when one card's summary is bad", () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    const page = runPage(
      pageOf(
        { run: RUN, summary: SUMMARY },
        { run: { ...RUN, run_id: "r-2" }, summary: { ...SUMMARY, run_id: "r-2", attempts: -3 } },
        { run: { ...RUN, run_id: "r-3" }, summary: { ...SUMMARY, run_id: "r-3" } },
      ),
    );
    expect(page.items.map((item) => item.run.run_id)).toEqual(["r-12345678", "r-2", "r-3"]);
    expect(page.items.map((item) => item.summary === null)).toEqual([false, true, false]);
    expect(warn).toHaveBeenCalledTimes(1);
    warn.mockRestore();
  });

  it("still fails the page for a malformed run", () => {
    expect(() => runPage(pageOf({ run: { ...RUN, state: 5 }, summary: null }))).toThrow(
      MalformedError,
    );
    expect(() => runPage(pageOf({ summary: null }))).toThrow(MalformedError);
    expect(() => runPage(pageOf({ run: RUN, summary: SUMMARY }, { run: "x" }))).toThrow(
      MalformedError,
    );
  });
});
