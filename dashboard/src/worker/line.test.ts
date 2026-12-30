import { describe, expect, it } from "vitest";
import type { RunItem, WorkerStatus } from "../api/types.ts";
import { workerLine } from "./line.ts";

const NOW = Date.parse("2026-12-01T12:00:00Z");
const CLOCK = /\d{2}:\d{2}/;

const base: WorkerStatus = {
  state: "none",
  since: null,
  step: null,
  wake_at: null,
  reason: null,
  last_seen: null,
  alert: null,
};

function run(state: string, updated: string): RunItem {
  return {
    run: {
      run_id: "r",
      project_id: "p",
      repository: "o/r",
      source_commit: "a",
      target_branch: "main",
      budget_total_usd: "1.00",
      state,
      version: 1,
      submitted_at: updated,
      updated_at: updated,
      deadline_at: updated,
    } as RunItem["run"],
    summary: null,
  };
}

const sleeping: WorkerStatus = {
  ...base,
  state: "asleep",
  since: "2026-12-01T10:00:00Z",
  reason: "idle",
};

describe("the worker line", () => {
  it("says nothing without a record, without an answer, or before a worker ever ran", () => {
    expect(workerLine(null, null, NOW)).toBeNull();
    expect(workerLine(base, null, NOW)).toBeNull();
  });

  it("says the worker is running, and the step in plain words when there is one", () => {
    const working: WorkerStatus = { ...base, state: "working", since: "2026-12-01T11:00:00Z" };
    expect(workerLine(working, null, NOW)?.text).toBe("Worker is running");
    const steps: [string, string][] = [
      ["carry", "working on a run"],
      ["publish", "publishing a run"],
      ["control", "applying a pause or cancel"],
      ["request", "reading a publish request"],
    ];
    for (const [step, words] of steps) {
      expect(workerLine({ ...working, step }, null, NOW)?.text).toBe(`Worker is running: ${words}`);
    }
    const slot = {
      run_id: "r",
      step: "carry",
      started_at: "2026-12-01T11:00:00Z",
      limit_seconds: 60,
    };
    expect(workerLine({ ...working, step: "carry", slots: [slot] }, null, NOW)?.text).toBe(
      "Worker is running: working on a run",
    );
    expect(
      workerLine({ ...working, step: "carry", slots: [slot, { ...slot, run_id: "s" }] }, null, NOW)
        ?.text,
    ).toBe("Worker is running: working on 2 runs");
    expect(
      workerLine({ ...working, step: "carry", slots: [slot, { ...slot, task_id: "t" }] }, null, NOW)
        ?.text,
    ).toBe("Worker is running: working on a run");
    expect(workerLine({ ...working, step: "unheard-of" }, null, NOW)?.text).toBe(
      "Worker is running",
    );
  });

  it("says why it sleeps", () => {
    expect(workerLine(sleeping, null, NOW)?.text).toBe("Worker is asleep: nothing to do");
    expect(workerLine({ ...sleeping, reason: "month" }, null, NOW)?.text).toBe(
      "Worker is asleep until the month turns",
    );
    expect(workerLine({ ...sleeping, reason: "owner" }, null, NOW)?.text).toBe(
      "Worker is asleep until you act",
    );
    expect(workerLine({ ...sleeping, reason: "damaged" }, null, NOW)?.text).toBe(
      "Worker is asleep: a damaged run is parked. It starts again if you cancel that run, it changes, or after a day",
    );
  });

  it("names a wake time as a clock time", () => {
    const line = workerLine({ ...sleeping, wake_at: "2026-12-01T14:30:00Z" }, null, NOW);
    expect(line?.text).toMatch(new RegExp(`^Worker is asleep until .*${CLOCK.source}$`));
  });

  it("says the machine starts within five minutes when a run came after it slept", () => {
    const text = "Worker is asleep. It starts within about five minutes.";
    const fresh = [run("queued", "2026-12-01T11:00:00Z")];
    expect(workerLine(sleeping, fresh, NOW)?.text).toBe(text);
    const running = [run("running", "2026-12-01T11:59:00Z")];
    expect(workerLine({ ...sleeping, wake_at: "2026-12-01T14:30:00Z" }, running, NOW)?.text).toBe(
      text,
    );
  });

  it("does not promise a start for a run that was already there, or one the owner holds", () => {
    const old = [run("running", "2026-12-01T09:00:00Z")];
    expect(workerLine(sleeping, old, NOW)?.text).toBe(
      "Worker is asleep. A waiting run has no start time",
    );
    const fresh = [run("queued", "2026-12-01T11:00:00Z")];
    expect(workerLine({ ...sleeping, reason: "month" }, fresh, NOW)?.text).toBe(
      "Worker is asleep until the month turns",
    );
    expect(workerLine({ ...sleeping, reason: "owner" }, fresh, NOW)?.text).toBe(
      "Worker is asleep until you act",
    );
    const done = [run("merged", "2026-12-01T11:00:00Z")];
    expect(workerLine(sleeping, done, NOW)?.text).toBe("Worker is asleep: nothing to do");
  });

  it("does not call a queued run nothing to do when it has no start time", () => {
    const queued = [run("queued", "2026-12-01T09:00:00Z")];
    const line = workerLine(sleeping, queued, NOW);
    expect(line?.text).toBe("Worker is asleep. A waiting run has no start time");
    const running = [run("running", "2026-12-01T09:00:00Z")];
    expect(workerLine(sleeping, running, NOW)?.text).toBe(line?.text);
    const waking = { ...sleeping, wake_at: "2026-12-01T14:30:00Z" };
    expect(workerLine(waking, queued, NOW)?.text).toMatch(/^Worker is asleep until /);
    const merged = [run("merged", "2026-12-01T09:00:00Z")];
    expect(workerLine(sleeping, merged, NOW)?.text).toBe("Worker is asleep: nothing to do");
  });

  it("says a wake time that has passed is due, then overdue, and never as a future one", () => {
    const due = workerLine({ ...sleeping, wake_at: "2026-12-01T11:57:00Z" }, null, NOW);
    expect(due?.text).toMatch(
      new RegExp(`^Worker is asleep\\. Its start is due at ${CLOCK.source}$`),
    );
    expect(due?.tone).toBe("quiet");
    const late = workerLine({ ...sleeping, wake_at: "2026-12-01T11:40:00Z" }, null, NOW);
    expect(late?.text).toMatch(
      new RegExp(`^Worker is asleep\\. Its start at ${CLOCK.source} is overdue$`),
    );
    expect(late?.tone).toBe("warn");
    const ahead = workerLine({ ...sleeping, wake_at: "2026-12-01T12:00:01Z" }, null, NOW);
    expect(ahead?.text).toMatch(/^Worker is asleep until /);
  });

  it("reads a wake time of exactly now as due and one of exactly five minutes ago as overdue", () => {
    const now = workerLine({ ...sleeping, wake_at: "2026-12-01T12:00:00Z" }, null, NOW);
    expect(now?.text).toMatch(/^Worker is asleep\. Its start is due at /);
    const justDue = workerLine({ ...sleeping, wake_at: "2026-12-01T11:55:01Z" }, null, NOW);
    expect(justDue?.text).toMatch(/^Worker is asleep\. Its start is due at /);
    const five = workerLine({ ...sleeping, wake_at: "2026-12-01T11:55:00Z" }, null, NOW);
    expect(five?.text).toMatch(/^Worker is asleep\. Its start at .* is overdue$/);
    expect(five?.tone).toBe("warn");
  });

  it("says the worker is starting, and late once the API says so", () => {
    const starting: WorkerStatus = {
      ...base,
      state: "starting",
      since: "2026-12-01T11:58:00Z",
      late: false,
    };
    const line = workerLine(starting, null, NOW);
    expect(line?.text).toMatch(
      new RegExp(`^Worker is starting\\. It was asked at ${CLOCK.source}\\.$`),
    );
    expect(line?.tone).toBe("quiet");
    const late = workerLine({ ...starting, late: true }, null, NOW);
    expect(late?.text).toMatch(
      new RegExp(`^Worker is late to start\\. It was asked at ${CLOCK.source}\\.$`),
    );
    expect(late?.tone).toBe("warn");
    const older: WorkerStatus = { ...base, state: "starting", since: "2026-12-01T11:58:00Z" };
    expect(workerLine(older, null, NOW)?.text).toContain("is starting");
    const alert = { kind: "start_failed", at: "2026-12-01T11:50:00Z" };
    expect(workerLine({ ...starting, alert }, null, NOW)?.text).toMatch(
      /^Worker is starting\. It was asked at \d{2}:\d{2}\. The last attempt to start the worker failed at/,
    );
  });

  it("warns that a silent worker has not answered since a time", () => {
    const silent: WorkerStatus = { ...base, state: "silent", last_seen: "2026-12-01T11:40:00Z" };
    const line = workerLine(silent, null, NOW);
    expect(line?.tone).toBe("warn");
    expect(line?.text).toMatch(new RegExp(`^Worker has not answered since ${CLOCK.source}$`));
  });

  it("adds one sentence for an alert, whatever the state", () => {
    const alert = { kind: "start_failed", at: "2026-12-01T11:50:00Z" };
    const line = workerLine({ ...sleeping, alert }, [run("queued", "2026-12-01T11:00:00Z")], NOW);
    expect(line?.text).toMatch(
      new RegExp(
        `^Worker is asleep\\. It starts within about five minutes\\. The last attempt to start the worker failed at ${CLOCK.source}\\.$`,
      ),
    );
    const other = workerLine({ ...sleeping, alert: { ...alert, kind: "no_heartbeat" } }, null, NOW);
    expect(other?.text).toContain("The worker stopped reporting and an alert was raised at");
    const dropped = workerLine(
      { ...sleeping, alert: { ...alert, kind: "dropped_notices" } },
      null,
      NOW,
    );
    expect(dropped?.text).toContain("The worker gave up sending some notices to your phone at");
    const unknown = workerLine({ ...sleeping, alert: { ...alert, kind: "new_kind" } }, null, NOW);
    expect(unknown?.text).toContain("The worker raised an alert at");
  });
});
