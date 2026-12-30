import { describe, expect, it } from "vitest";
import type { RunItem, WorkerStatus } from "../api/types.ts";
import { slotRows, span } from "./slots.ts";

const NOW = Date.parse("2026-12-01T12:00:00Z");

function loadedRun(id: string, project: string): RunItem {
  return { run: { run_id: id, project_id: project }, summary: null } as RunItem;
}

const loaded = [loadedRun("run-a", "api")];

const working: WorkerStatus = {
  state: "working",
  since: "2026-12-01T10:00:00Z",
  step: "carry",
  wake_at: null,
  reason: null,
  last_seen: null,
  alert: null,
};

describe("span", () => {
  it("reads seconds, minutes and hours", () => {
    expect(span(45_000)).toBe("45 s");
    expect(span(12 * 60_000)).toBe("12 min");
    expect(span(3 * 3_600_000)).toBe("3 h");
    expect(span(3 * 3_600_000 + 5 * 60_000)).toBe("3 h 5 min");
    expect(span(-5)).toBe("0 s");
  });
});

describe("slotRows", () => {
  it("lists each slot with its time, then each waiting run", () => {
    const rows = slotRows(
      {
        ...working,
        slots: [
          {
            run_id: "run-a",
            step: "carry",
            started_at: "2026-12-01T11:48:00Z",
            limit_seconds: 3600,
          },
        ],
        waiting: [
          { run_id: "run-b", reason: "waiting for a slot: 1 running, none ahead", since: "x" },
        ],
      },
      loaded,
      NOW,
    );
    expect(rows).toEqual([
      {
        runId: "run-a",
        title: "api \u00b7 run-a",
        text: "attempt running 12 min of 1 h",
        tone: "quiet",
        waiting: false,
      },
      {
        runId: "run-b",
        title: "run-b",
        text: "waiting for a slot: 1 running, none ahead",
        tone: "quiet",
        waiting: true,
      },
    ]);
  });

  it("names the task of each step and wait that has one", () => {
    const began = "2026-12-01T11:48:00Z";
    const rows = slotRows(
      {
        ...working,
        slots: [
          { run_id: "run-a", step: "carry", started_at: began, limit_seconds: 3600 },
          {
            run_id: "run-a",
            task_id: "parse",
            step: "carry",
            started_at: began,
            limit_seconds: 3600,
          },
        ],
        waiting: [{ run_id: "run-a", task_id: "lint", reason: "waiting for a slot", since: began }],
      },
      loaded,
      NOW,
    );
    expect(rows.map((row) => row.title)).toEqual([
      "api \u00b7 run-a",
      "api \u00b7 run-a \u00b7 parse",
      "api \u00b7 run-a \u00b7 lint",
    ]);
  });

  it("marks a step past its limit", () => {
    const [row] = slotRows(
      {
        ...working,
        slots: [
          {
            run_id: "run-a",
            step: "carry",
            started_at: "2026-12-01T10:30:00Z",
            limit_seconds: 1800,
          },
        ],
      },
      loaded,
      NOW,
    );
    expect(row?.tone).toBe("warn");
    expect(row?.text).toBe("attempt running 1 h 30 min, past its 30 min limit");
  });

  it("lists nothing for an older API, a missing status, or a worker that is not working", () => {
    expect(slotRows(working, null, NOW)).toEqual([]);
    expect(slotRows(null, null, NOW)).toEqual([]);
    const slot = {
      run_id: "r",
      step: "carry",
      started_at: "2026-12-01T11:00:00Z",
      limit_seconds: 60,
    };
    expect(slotRows({ ...working, state: "silent", slots: [slot] }, null, NOW)).toEqual([]);
  });
});
