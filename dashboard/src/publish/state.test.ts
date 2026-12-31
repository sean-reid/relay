import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import { ApiError } from "../api/client.ts";
import type { PublishRequest, RunDetail, RunState } from "../api/types.ts";
import {
  announcement,
  publishBranch,
  publishView,
  LATE_PREFIXES,
  runMoved,
  swallowRepeat,
  type PublishView,
} from "./state.ts";

function detail(state: RunState, request: Partial<PublishRequest> | null): RunDetail {
  return {
    run: {
      run_id: "0194f5a0-0000-7000-8000-000000000001",
      project_id: "p",
      repository: "o/r",
      source_commit: "a".repeat(40),
      target_branch: "main",
      budget_total_usd: "1.00",
      state,
      version: 4,
      submitted_at: "2026-11-27T09:00:00Z",
      updated_at: "2026-11-27T09:10:00Z",
      deadline_at: "2026-11-27T20:00:00Z",
    },
    tasks: [],
    candidate: null,
    pull_request: null,
    questions: [],
    escalation: null,
    estimate: null,
    carry: null,
    carry_damaged: false,
    breaker: null,
    breaker_damaged: false,
    damaged: [],
    hints: [],
    live: [],
    control: null,
    control_damaged: false,
    publish_request:
      request === null
        ? null
        : {
            run_id: "0194f5a0-0000-7000-8000-000000000001",
            requested_by: { kind: "owner", id: "o" },
            requested_at: "2026-11-27T09:20:00Z",
            run_version: 4,
            problem: null,
            attempted_at: null,
            ...request,
          },
  };
}

const FIXTURE = join(import.meta.dirname, "../../../fixtures/late-problems.json");

describe("publishView", () => {
  it("offers the button only to a publishing run with no request", () => {
    expect(publishView(detail("publishing", null))).toEqual({ kind: "ready" });
    for (const state of [
      "queued",
      "running",
      "verifying",
      "completed_with_pr",
      "failed",
    ] as const) {
      expect(publishView(detail(state, null)), state).toEqual({ kind: "none" });
    }
  });

  it("shows each sentence relay writes for a pull request left on a run that ended", () => {
    const shared = JSON.parse(readFileSync(FIXTURE, "utf8")) as {
      prefixes: string[];
      problems: string[];
    };
    expect(LATE_PREFIXES).toEqual(shared.prefixes);
    for (const problem of shared.problems) {
      const request = { problem, attempted_at: "2026-11-27T09:21:00Z" };
      expect(publishView(detail("cancelled", request)), problem).toEqual({
        kind: "opened",
        problem,
      });
    }
    const ordinary = { problem: "The branch is taken.", attempted_at: "2026-11-27T09:21:00Z" };
    expect(publishView(detail("cancelled", ordinary))).toEqual({ kind: "none" });
  });

  it("shows a pending request with its time, and no button", () => {
    expect(publishView(detail("publishing", {}))).toEqual({
      kind: "pending",
      requestedAt: "2026-11-27T09:20:00Z",
    });
  });

  it("shows a failed request with its problem", () => {
    const view = publishView(
      detail("publishing", {
        problem: "The branch is taken.",
        attempted_at: "2026-11-27T09:21:00Z",
      }),
    );
    expect(view).toEqual({
      kind: "failed",
      problem: "The branch is taken.",
      attemptedAt: "2026-11-27T09:21:00Z",
    });
  });

  it("treats a request made at another run version as no request", () => {
    expect(publishView(detail("publishing", { run_version: 3 }))).toEqual({ kind: "ready" });
    expect(
      publishView(detail("publishing", { run_version: 3, problem: "No.", attempted_at: "t" })),
    ).toEqual({ kind: "ready" });
  });

  it("ignores a request on a run that is not publishing", () => {
    for (const state of ["running", "verifying", "completed_with_pr", "failed"] as const) {
      expect(publishView(detail(state, {})), state).toEqual({ kind: "none" });
      expect(publishView(detail(state, { problem: "No.", attempted_at: "t" })), state).toEqual({
        kind: "none",
      });
    }
  });

  it("shows nothing once the run left publishing, whatever the request says", () => {
    expect(publishView(detail("completed_with_pr", {}))).toEqual({ kind: "none" });
  });
});

describe("publishBranch", () => {
  it("is the branch agentctl publish pushes", () => {
    expect(publishBranch("c6bbaccc-1111-4222-8333-444444444444")).toBe("relay/run-c6bbaccc");
  });
});

describe("announcement", () => {
  const ready: PublishView = { kind: "ready" };
  const pending: PublishView = { kind: "pending", requestedAt: "t" };
  const failed: PublishView = { kind: "failed", problem: "No.", attemptedAt: null };

  it("says nothing on the first render or when nothing changed", () => {
    expect(announcement(null, pending, false)).toBeNull();
    expect(announcement(pending, pending, false)).toBeNull();
  });

  it("announces a request, a failure, and a run that moved on", () => {
    expect(announcement(ready, pending, false)).toBe("Publishing requested.");
    expect(announcement(pending, failed, false)).toBe("Publishing failed. No.");
    expect(announcement(pending, { kind: "none" }, true)).toBe("The pull request is open.");
    expect(announcement(pending, { kind: "none" }, false)).toBe("The run is no longer publishing.");
    expect(announcement(ready, { kind: "none" }, false)).toBeNull();
    expect(announcement(failed, pending, false)).toBe("Publishing requested.");
  });
});

describe("runMoved", () => {
  it("is true only for the two conflicts that say the run moved", () => {
    expect(runMoved(new ApiError("conflict", 409, "x", "stale_version"))).toBe(true);
    expect(runMoved(new ApiError("conflict", 409, "x", "not_publishing"))).toBe(true);
    expect(runMoved(new ApiError("conflict", 409, "x", "idempotency_conflict"))).toBe(false);
    expect(runMoved(new ApiError("conflict", 409, "x"))).toBe(false);
    expect(runMoved(new ApiError("server", 500, "x"))).toBe(false);
    expect(runMoved(new Error("x"))).toBe(false);
  });
});

describe("swallowRepeat", () => {
  it("stops a repeated keydown from clicking again, and lets the first one through", () => {
    let stopped = 0;
    const press = (repeat: boolean) => ({
      repeat,
      preventDefault: () => {
        stopped += 1;
      },
    });
    expect(swallowRepeat(press(false))).toBe(false);
    expect(stopped).toBe(0);
    expect(swallowRepeat(press(true))).toBe(true);
    expect(stopped).toBe(1);
  });
});
