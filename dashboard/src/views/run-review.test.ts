import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AttemptRecord, RunTask } from "../api/types.ts";
import { stubDom } from "../testing/fake-dom.ts";
import { taskCard } from "./run-parts.ts";

beforeEach(stubDom);
afterEach(() => {
  vi.unstubAllGlobals();
});

const FINDING = { file: "src/api.txt", line: 1, problem: "It does not say what reach returns." };

function attempt(extra: Partial<AttemptRecord>): AttemptRecord {
  return {
    attempt_id: "api-1",
    number: 1,
    state: "accepted",
    failure_category: null,
    detail: "",
    checks: [],
    ...extra,
  };
}

function task(extra: Partial<RunTask>): RunTask {
  return {
    id: "api",
    kind: "code",
    depends_on: [],
    environment: "shell@project",
    route_policy: "standard-code@1",
    model_budget_usd: "1.00",
    checks: ["api-snapshot"],
    record: { state: "accepted", blocker: "" },
    attempts: [],
    ...extra,
  };
}

describe("a change task's card", () => {
  it("names the level beside the kind", () => {
    expect(taskCard(task({ change: true })).textContent).toContain(
      "change, reviewed on acceptance",
    );
    expect(taskCard(task({})).textContent).not.toContain("reviewed on acceptance");
  });

  it("shows what a review decided and each finding it made", () => {
    const rejected = attempt({
      attempt_id: "api-2",
      number: 2,
      review: {
        subject: "api-1",
        candidate: "a".repeat(40),
        reviewer_model: "claude-opus-5-5",
        verdict: { verdict: "reject", findings: [FINDING] },
      },
    });
    const text = taskCard(task({ change: true, attempts: [rejected] })).textContent;
    expect(text).toContain("Review of api-1 by claude-opus-5-5: rejected, 1 finding");
    expect(text).toContain("src/api.txt:1: It does not say what reach returns.");
  });

  it("shows a turned-down candidate's category and its findings from the next attempt's feedback", () => {
    const turned = attempt({
      state: "rejected",
      failure_category: "review",
      detail: `the review rejected the candidate\nsrc/api.txt:1: ${FINDING.problem}`,
    });
    const text = taskCard(task({ change: true, attempts: [turned] })).textContent;
    expect(text).toContain("review: the review rejected the candidate");
    expect(text).toContain(`src/api.txt:1: ${FINDING.problem}`);
  });
});
