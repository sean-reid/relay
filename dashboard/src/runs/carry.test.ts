import { describe, expect, it } from "vitest";
import type { RunCarry, RunTask } from "../api/types.ts";
import { originOf, planText, reopenedReason, taskRows } from "./carry.ts";

function task(id: string, extra: Partial<RunTask> = {}): RunTask {
  return {
    id,
    kind: "code",
    depends_on: [],
    environment: "shell@project",
    route_policy: "standard-code@1",
    model_budget_usd: "1.00",
    checks: [],
    record: null,
    attempts: [],
    ...extra,
  };
}

const CARRY: RunCarry = {
  from_run: "earlier",
  merge_untried: false,
  carried: [
    { id: "api", from_run: "earlier", from_task: "api", attempt: "api-1", spent_usd: "0.0125" },
  ],
  reopened: [{ id: "guide", reason: "check guide-covers-api changed" }],
};

describe("originOf", () => {
  const carried = task("api", {
    record: {
      state: "accepted",
      blocker: "",
      carried: { run_id: "earlier", task_id: "api", attempt_id: "api-1" },
    },
  });

  it("names the run and attempt the task came from, and what was spent there", () => {
    expect(originOf(carried, CARRY)).toEqual({
      run_id: "earlier",
      attempt_id: "api-1",
      spent_usd: "0.0125",
    });
  });

  it("still names the source when the carry block is missing", () => {
    expect(originOf(carried, null)?.spent_usd).toBeNull();
  });

  it("is null for a task that ran in this run", () => {
    expect(
      originOf(task("guide", { record: { state: "accepted", blocker: "" } }), CARRY),
    ).toBeNull();
  });
});

describe("reopenedReason", () => {
  it("gives the reason as recorded", () => {
    expect(reopenedReason(task("guide"), CARRY)).toBe("check guide-covers-api changed");
    expect(reopenedReason(task("api"), CARRY)).toBeNull();
    expect(reopenedReason(task("guide"), null)).toBeNull();
  });
});

describe("taskRows", () => {
  const plan = { summary: "split", tasks: ["api-reach", "api-join"] };

  it("nests the sub-tasks of a plan under their task, in plan order", () => {
    const rows = taskRows([
      task("api", { plan }),
      task("api-join"),
      task("api-reach"),
      task("guide"),
    ]);
    expect(rows.map((row) => row.task.id)).toEqual(["api", "guide"]);
    expect(rows[0]?.subs.map((sub) => sub.id)).toEqual(["api-reach", "api-join"]);
    expect(rows[1]?.subs).toEqual([]);
  });

  it("leaves a plan's missing sub-tasks out and a task that names itself alone", () => {
    const rows = taskRows([task("api", { plan: { summary: "s", tasks: ["api", "gone"] } })]);
    expect(rows).toHaveLength(1);
    expect(rows[0]?.subs).toEqual([]);
  });
});

describe("planText", () => {
  it("counts the sub-tasks and says the summary", () => {
    expect(planText(task("api", { plan: { summary: "two files", tasks: [] } }), 3)).toBe(
      "Split into 3 tasks: two files",
    );
    expect(planText(task("api"), 0)).toBeNull();
  });
});
