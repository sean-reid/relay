import { afterEach, describe, expect, it, vi } from "vitest";
import { runDetail } from "./validate.ts";

const RUN = {
  run_id: "r-12345678",
  project_id: "p",
  repository: "o/r",
  source_commit: "a".repeat(40),
  target_branch: "main",
  budget_total_usd: "14.00",
  state: "publishing",
  submitted_at: "2026-11-26T10:00:00Z",
  updated_at: "2026-11-26T10:00:00Z",
  deadline_at: "2026-11-26T20:00:00Z",
};
const POOL = {
  to: "top-code@1",
  task_budget_usd: "4.00",
  max_attempts: 2,
  pool_usd: "8.00",
  spent_usd: "1.75",
  left_usd: "6.25",
};
const FIGURES = {
  rung: 1,
  escalated: true,
  escalated_on_attempt: 2,
  rung_0_usd: "0.41",
  rung_1_usd: "1.75",
};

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

describe("a run's escalation", () => {
  it("reads the pool and each task's figures", () => {
    const found = runDetail(detail({ escalation: POOL }, { escalation: FIGURES }));
    expect(found.escalation).toEqual(POOL);
    expect(found.tasks[0]?.escalation).toEqual(FIGURES);
  });

  it("is null for an API that sends no escalation at all", () => {
    const found = runDetail(detail({}));
    expect(found.escalation).toBeNull();
    expect(found.tasks[0]).not.toHaveProperty("escalation");
  });

  it("is dropped, with a warning, when the API sends it in a shape it does not know", () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    const found = runDetail(
      detail({ escalation: { ...POOL, pool_usd: 8 } }, { escalation: { rung: "one" } }),
    );
    expect(found.escalation).toBeNull();
    expect(found.tasks[0]).not.toHaveProperty("escalation");
    expect(warn).toHaveBeenCalledTimes(2);
  });
});
