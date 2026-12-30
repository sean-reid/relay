import { describe, expect, it } from "vitest";
import type { AttemptRecord, RunEscalation, RunTask } from "../api/types.ts";
import { attemptEscalation, escalatedTo, poolText, tierText } from "./escalation.ts";

const POOL: RunEscalation = {
  to: "top-code@1",
  task_budget_usd: "4.00",
  max_attempts: 2,
  pool_usd: "8.00",
  committed_usd: "1.75",
  free_usd: "6.25",
  over_committed: false,
  can_escalate: true,
};

function attempt(number: number, rung: number, route_policy: string): AttemptRecord {
  return {
    attempt_id: `api-${number.toString()}`,
    number,
    state: "rejected",
    failure_category: null,
    detail: "",
    route_policy,
    rung,
    checks: [],
  };
}

function task(attempts: AttemptRecord[], escalated?: boolean): RunTask {
  return {
    id: "api",
    kind: "code",
    depends_on: [],
    environment: "shell@project",
    route_policy: "standard-code@1",
    model_budget_usd: "1.00",
    checks: [],
    record: null,
    attempts,
    ...(escalated === undefined
      ? {}
      : {
          escalation: {
            rung: 1,
            escalated,
            escalated_on_attempt: null,
            rung_0_usd: "0.41",
            rung_1_usd: "0.00",
          },
        }),
  };
}

describe("attemptEscalation", () => {
  it("names the policy an attempt above rung 0 ran under", () => {
    expect(attemptEscalation(attempt(2, 1, "top-code@1"))).toBe("moved up to top-code@1");
  });

  it('says nothing on its own policy, and says "stronger model" without a policy', () => {
    expect(attemptEscalation(attempt(1, 0, "standard-code@1"))).toBeNull();
    const bare: AttemptRecord = { ...attempt(2, 1, "") };
    delete bare.route_policy;
    expect(attemptEscalation(bare)).toBe("stronger model");
  });
});

describe("tierText", () => {
  it("is the task's own policy while it has not escalated", () => {
    expect(tierText(task([attempt(1, 0, "standard-code@1")]), null)).toBe("standard-code@1");
    expect(tierText(task([attempt(1, 0, "standard-code@1")]), POOL)).toBe("standard-code@1");
  });

  it("adds the policy the latest attempt above its own ran under", () => {
    const found = task([attempt(1, 0, "standard-code@1"), attempt(2, 1, "top-code@1")]);
    expect(tierText(found, POOL)).toBe("standard-code@1, moved up to top-code@1");
    expect(tierText(found, null)).toBe("standard-code@1, moved up to top-code@1");
  });

  it("names the run's target for a task moved up that has not run there yet", () => {
    const waiting = task([attempt(1, 0, "standard-code@1")], true);
    expect(escalatedTo(waiting, POOL)).toBe("top-code@1");
    expect(escalatedTo(waiting, null)).toBeNull();
  });
});

describe("poolText", () => {
  it("gives the pool, what is committed, what is free and what one more escalation needs", () => {
    expect(poolText(POOL)).toBe(
      "Set aside for stronger models: $8.00, $1.75 used or reserved, $6.25 free. Moving another task up needs $4.00.",
    );
  });

  it("says when the pool is over-committed and shows the free figure it is given", () => {
    const over = { ...POOL, committed_usd: "8.00", free_usd: "0.00", over_committed: true };
    expect(poolText({ ...over, pool_usd: "6.00" })).toBe(
      "Set aside for stronger models: $6.00, $8.00 used or reserved, more than was set aside, $0.00 free. Moving another task up needs $4.00.",
    );
  });

  it("says the spend cannot be read and shows no free figure", () => {
    const text = poolText({ ...POOL, committed_usd: null, free_usd: null });
    expect(text).toBe(
      "Set aside for stronger models: $8.00. How much of it is used cannot be read. Moving another task up needs $4.00.",
    );
    expect(text).not.toContain("free");
  });

  it("never says rung", () => {
    expect(poolText(POOL).toLowerCase()).not.toContain("rung");
  });
});
