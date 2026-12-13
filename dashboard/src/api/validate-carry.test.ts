import { afterEach, describe, expect, it, vi } from "vitest";
import { runDetail } from "./validate.ts";

const RUN = {
  run_id: "r-12345678",
  project_id: "p",
  repository: "o/r",
  source_commit: "a".repeat(40),
  target_branch: "main",
  budget_total_usd: "6.00",
  state: "publishing",
  submitted_at: "2026-11-26T10:00:00Z",
  updated_at: "2026-11-26T10:00:00Z",
  deadline_at: "2026-11-26T20:00:00Z",
};
const CARRY = {
  from_run: "e-98765432",
  merge_untried: true,
  carried: [
    { id: "api", from_run: "e-98765432", from_task: "api", attempt: "api-1", spent_usd: "0.0125" },
    { id: "cli", from_run: "e-98765432", from_task: "cli", attempt: "cli-1", spent_usd: null },
  ],
  reopened: [{ id: "guide", reason: "its dependency api reopens" }],
};
const ORIGIN = { run_id: "e-98765432", task_id: "api", attempt_id: "api-1" };
const PLAN = { summary: "two files, then a join", tasks: ["api-reach", "api-join"] };

function detail(extra: Record<string, unknown>, task: Record<string, unknown> = {}): unknown {
  return {
    run: RUN,
    tasks: [
      { id: "api", kind: "code", depends_on: [], checks: [], record: null, attempts: [], ...task },
    ],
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

describe("a run's carry record", () => {
  it("reads what the API sends", () => {
    expect(runDetail(detail({ carry: CARRY })).carry).toEqual(CARRY);
  });

  it("is null when the API sends none", () => {
    const found = runDetail(detail({}));
    expect(found.carry).toBeNull();
    expect(found.carry_damaged).toBe(false);
  });

  it("reads the flag for a record the API could not read", () => {
    expect(runDetail(detail({ carry_damaged: true })).carry_damaged).toBe(true);
  });

  it("is dropped, with a warning, when it is in a shape this page does not know", () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    const odd = { ...CARRY, carried: [{ id: "api", spent_usd: 3 }] };
    expect(runDetail(detail({ carry: odd })).carry).toBeNull();
    expect(runDetail(detail({ carry: { ...CARRY, merge_untried: "yes" } })).carry).toBeNull();
    expect(warn).toHaveBeenCalledTimes(2);
  });
});

describe("a task's carried and split facts", () => {
  it("reads where a task was carried from, its join and its plan", () => {
    const record = { state: "accepted", blocker: "", carried: ORIGIN, joined_by: "api-join" };
    const found = runDetail(detail({}, { record, plan: PLAN })).tasks[0];
    expect(found?.record).toEqual(record);
    expect(found?.plan).toEqual(PLAN);
  });

  it("drops what it cannot read and still shows the task", () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    const record = { state: "accepted", blocker: "", carried: { run_id: 7 }, joined_by: 3 };
    const found = runDetail(detail({}, { record, plan: { summary: "x", tasks: [4] } })).tasks[0];
    expect(found?.record).toEqual({ state: "accepted", blocker: "" });
    expect(found).not.toHaveProperty("plan");
    expect(warn).toHaveBeenCalledTimes(2);
  });
});
