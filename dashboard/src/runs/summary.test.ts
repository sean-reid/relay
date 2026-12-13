import { describe, expect, it } from "vitest";
import type { RunSummary, TaskState } from "../api/types.ts";
import { overspent, spendLine, spentShare, taskLine } from "./summary.ts";

function summary(counts: Partial<Record<TaskState, number>>, settled = "0.0792"): RunSummary {
  return {
    run_id: "r-1",
    tasks: {
      pending: 0,
      ready: 0,
      running: 0,
      verifying: 0,
      blocked: 0,
      splitting: 0,
      accepted: 0,
      failed: 0,
      cancelled: 0,
      ...counts,
    },
    attempts: 1,
    settled_usd: settled,
    blocker: null,
    updated_at: "2026-11-26T10:00:00Z",
  };
}

describe("taskLine", () => {
  it("counts accepted tasks against all of them", () => {
    expect(taskLine(summary({ accepted: 1, running: 1 }))).toBe("1 of 2 tasks accepted, 1 running");
    expect(taskLine(summary({ accepted: 1 }))).toBe("1 of 1 task accepted");
  });

  it("says the rest, so the parts add up to the total", () => {
    expect(taskLine(summary({ accepted: 1, blocked: 1, pending: 1, ready: 1 }))).toBe(
      "1 of 4 tasks accepted, 1 blocked, 2 waiting",
    );
    expect(taskLine(summary({ accepted: 2, running: 1, failed: 1, cancelled: 3 }))).toBe(
      "2 of 7 tasks accepted, 1 failed, 1 running, 3 cancelled",
    );
    expect(taskLine(summary({ verifying: 1, pending: 2 }))).toBe(
      "0 of 3 tasks accepted, 1 verifying, 2 waiting",
    );
  });

  it("says nothing for a run with no tasks yet", () => {
    expect(taskLine(summary({}))).toBeNull();
  });
});

describe("spendLine", () => {
  it("shows settled spend to four places against the run budget", () => {
    expect(spendLine(summary({}, "0.0792"), "1.00")).toBe("$0.0792 of $1.00");
    expect(spendLine(summary({}, "0"), "20.00")).toBe("$0.0000 of $20.00");
    expect(spendLine(summary({}, "0.00001"), "1.50")).toBe("<$0.0001 of $1.50");
  });
});

describe("spentShare", () => {
  it("is the settled spend over the budget, held between 0 and 1", () => {
    expect(spentShare(summary({}, "0.25"), "1.00")).toBe(0.25);
    expect(spentShare(summary({}, "3.00"), "1.00")).toBe(1);
    expect(spentShare(summary({}, "0"), "1.00")).toBe(0);
  });

  it("is zero when the budget is zero or unreadable", () => {
    expect(spentShare(summary({}, "1.00"), "0.00")).toBe(0);
    expect(spentShare(summary({}, "1.00"), "lots")).toBe(0);
  });
});

describe("overspent", () => {
  it("is true only when settled spend is past the budget", () => {
    expect(overspent(summary({}, "1.00"), "1.00")).toBe(false);
    expect(overspent(summary({}, "1.01"), "1.00")).toBe(true);
    expect(overspent(summary({}, "0"), "1.00")).toBe(false);
  });
});
