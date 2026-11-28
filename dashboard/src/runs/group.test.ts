import { describe, expect, it } from "vitest";
import type { RunItem, RunState } from "../api/types.ts";
import { groupOf, groupRuns, mergeRuns, pillFor } from "./group.ts";

const ALL: RunState[] = [
  "draft",
  "preflight",
  "ready",
  "needs_input",
  "queued",
  "running",
  "verifying",
  "publishing",
  "paused",
  "merged",
  "completed_with_pr",
  "incomplete",
  "failed",
  "cancelled",
];

function run(id: string, state: RunState): RunItem {
  return {
    summary: null,
    run: {
      run_id: id,
      project_id: "demo",
      repository: "o/r",
      source_commit: "a".repeat(40),
      target_branch: "main",
      budget_total_usd: "1.00",
      state,
      version: 1,
      submitted_at: "2026-11-26T10:00:00Z",
      updated_at: "2026-11-26T10:00:00Z",
      deadline_at: "2026-11-26T20:00:00Z",
    },
  };
}

function withState(item: RunItem, state: RunState): RunItem {
  return { ...item, run: { ...item.run, state } };
}

describe("groupOf", () => {
  it("puts every run state in exactly one group", () => {
    for (const state of ALL) expect(["needs_you", "active", "finished"]).toContain(groupOf(state));
  });

  it("sends states that wait on the owner to needs you", () => {
    expect(groupOf("needs_input")).toBe("needs_you");
    expect(groupOf("publishing")).toBe("needs_you");
    expect(groupOf("paused")).toBe("needs_you");
  });

  it("keeps every terminal state in finished", () => {
    for (const state of [
      "merged",
      "completed_with_pr",
      "incomplete",
      "failed",
      "cancelled",
    ] as const) {
      expect(groupOf(state)).toBe("finished");
    }
  });

  it("keeps work in flight active", () => {
    for (const state of ["queued", "running", "verifying", "preflight"] as const) {
      expect(groupOf(state)).toBe("active");
    }
  });
});

describe("an unknown state", () => {
  it("goes to needs you, where the owner will look at it", () => {
    expect(groupOf("something_new")).toBe("needs_you");
    const grouped = groupRuns([withState(run("r-9", "running"), "something_new" as RunState)]);
    expect(grouped.needs_you).toHaveLength(1);
  });
});

describe("groupRuns", () => {
  it("keeps the order it was given inside each group", () => {
    const grouped = groupRuns([
      run("r-1", "running"),
      run("r-2", "failed"),
      run("r-3", "needs_input"),
      run("r-4", "running"),
      run("r-5", "merged"),
    ]);
    expect(grouped.active.map((r) => r.run.run_id)).toEqual(["r-1", "r-4"]);
    expect(grouped.needs_you.map((r) => r.run.run_id)).toEqual(["r-3"]);
    expect(grouped.finished.map((r) => r.run.run_id)).toEqual(["r-2", "r-5"]);
  });
});

describe("pillFor", () => {
  it("gives every state a text label, so colour is never the only cue", () => {
    for (const state of ALL) expect(pillFor(state).label.length).toBeGreaterThan(2);
  });

  it("labels an unknown state in plain words", () => {
    expect(pillFor("brand_new_state").label).toBe("brand new state");
  });
});

describe("mergeRuns", () => {
  it("prefers the fresh page and drops older duplicates", () => {
    const merged = mergeRuns(
      [run("r-1", "merged"), run("r-2", "running")],
      [run("r-2", "queued"), run("r-3", "failed")],
    );
    expect(merged.map((r) => [r.run.run_id, r.run.state])).toEqual([
      ["r-1", "merged"],
      ["r-2", "running"],
      ["r-3", "failed"],
    ]);
  });
});
