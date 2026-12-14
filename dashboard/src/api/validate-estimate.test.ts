import { afterEach, describe, expect, it, vi } from "vitest";
import { runDetail } from "./validate.ts";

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
const ESTIMATE = {
  min_history: 5,
  runs_read: 12,
  as_of: "2026-12-12",
  advice: { model: "jev-1.14.0", wording_version: "1", asked_at: "2026-12-12T10:00:00Z" },
  advice_note: null,
  tasks: [
    {
      id: "api",
      history: 6,
      low_usd: "0.20",
      high_usd: "0.50",
      budget_usd: "1.00",
      pass_chance: 0.8,
    },
    {
      id: "guide",
      history: 0,
      low_usd: null,
      high_usd: null,
      budget_usd: "0.50",
      pass_chance: null,
    },
  ],
};

function detail(extra: Record<string, unknown>): unknown {
  return {
    run: RUN,
    tasks: [],
    candidate: null,
    pull_request: null,
    publish_request: null,
    control: null,
    control_damaged: false,
    questions: [],
    damaged: [],
    ...extra,
  };
}

afterEach(() => {
  vi.restoreAllMocks();
});

describe("a run's estimate", () => {
  it("reads the cost ranges, the chances and where they came from", () => {
    expect(runDetail(detail({ estimate: ESTIMATE })).estimate).toEqual(ESTIMATE);
  });

  it("reads an estimate made without asking for chances", () => {
    const plain = { ...ESTIMATE, advice: null, advice_note: "not asked: no key is configured" };
    expect(runDetail(detail({ estimate: plain })).estimate?.advice_note).toBe(plain.advice_note);
  });

  it("is null for an API that sends none, which is every API with the route off", () => {
    expect(runDetail(detail({})).estimate).toBeNull();
    expect(runDetail(detail({ estimate: null })).estimate).toBeNull();
  });

  it.each([
    ["a chance above one", { pass_chance: 1.5 }],
    ["a chance that is text", { pass_chance: "high" }],
    ["a budget that is a number", { budget_usd: 1 }],
    ["a range with one end", { low_usd: "0.20", high_usd: 5 }],
  ])("is dropped, with a warning, for %s", (_name, bad) => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    const broken = { ...ESTIMATE, tasks: [{ ...ESTIMATE.tasks[0], ...bad }] };
    expect(runDetail(detail({ estimate: broken })).estimate).toBeNull();
    expect(warn).toHaveBeenCalledTimes(1);
  });

  it("is dropped when it is not an object", () => {
    vi.spyOn(console, "warn").mockImplementation(() => undefined);
    expect(runDetail(detail({ estimate: [] })).estimate).toBeNull();
  });
});
