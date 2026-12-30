import { describe, expect, it } from "vitest";
import type {
  AttemptRecord,
  CheckRecord,
  RunDetail,
  RunEvent,
  RunState,
  RunTask,
} from "../api/types.ts";
import { whatHappened } from "./failure.ts";

const check = (id: string, outcome: string, detail: string): CheckRecord => ({
  check_id: id,
  outcome,
  detail,
});

function task(id: string, state: string, blocker: string, checks: CheckRecord[] = []): RunTask {
  return {
    id,
    record: { state, blocker },
    attempts: [{ detail: "", checks } as unknown as AttemptRecord],
  } as unknown as RunTask;
}

function detail(state: RunState, tasks: RunTask[], combined: CheckRecord[] = []): RunDetail {
  return {
    run: { state },
    tasks,
    candidate: { checks: combined },
  } as unknown as RunDetail;
}

const moved = (entity: string, state: string, rationale: string): RunEvent =>
  ({ entity, new_state: state, rationale }) as unknown as RunEvent;

describe("whatHappened", () => {
  it("gives the run's own reason when no task or check holds one", () => {
    const events = [
      moved("run", "failed", "a protected path was changed"),
      moved("task", "failed", "not the run's"),
    ];
    expect(whatHappened(detail("failed", [task("api", "accepted", "")]), events)).toBe(
      "a protected path was changed",
    );
    expect(whatHappened(detail("incomplete", []), events)).toBeNull();
  });

  it("names the check, the task and the reason", () => {
    const failed = task("parse-codes", "failed", "two attempts failed", [
      check("parses", "passed", ""),
      check("match-uses-supplier-code", "failed", "exited with status 1\nmore output"),
    ]);
    expect(whatHappened(detail("failed", [task("a", "accepted", ""), failed]), [])).toBe(
      "match-uses-supplier-code failed in task parse-codes: exited with status 1",
    );
  });

  it("names a failed combined check", () => {
    const combined = [check("builds", "environment_error", "no image")];
    expect(whatHappened(detail("failed", [], combined), [])).toBe(
      "builds environment error on the combined result: no image",
    );
  });

  it("falls back to the task's own reason when no check failed", () => {
    expect(whatHappened(detail("incomplete", [task("api", "blocked", "out of budget")]), [])).toBe(
      "task api blocked: out of budget",
    );
  });

  it("says nothing when the run holds no reason or did not fail", () => {
    expect(whatHappened(detail("failed", [task("api", "pending", "")]), [])).toBeNull();
    expect(whatHappened(detail("running", [task("api", "failed", "x")]), [])).toBeNull();
  });
});
