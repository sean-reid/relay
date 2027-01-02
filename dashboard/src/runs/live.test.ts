import { describe, expect, it } from "vitest";
import { lenientLive } from "../api/validate-live.ts";
import type { AttemptRecord, LiveAttempt, RunTask } from "../api/types.ts";
import { liveActivity, liveLine, span } from "./live.ts";

const NOW = Date.parse("2026-11-27T10:00:00Z");
const ago = (seconds: number): string => new Date(NOW - seconds * 1000).toISOString();

function task(state: string, attempt: string, number = 1): RunTask {
  return {
    id: "api",
    record: { state, blocker: "" },
    attempts: [{ number, state: attempt } as AttemptRecord],
  } as unknown as RunTask;
}

const ENTRY: LiveAttempt = {
  task_id: "api",
  attempt: 1,
  step: "working",
  started_at: ago(6 * 60),
  at: ago(5),
  last_request_at: ago(20),
  calling: false,
  spent_usd: "0.420000000",
  stale: false,
};

const line = (changes: Partial<LiveAttempt> = {}): string | null =>
  liveLine(task("running", "running"), [{ ...ENTRY, ...changes }], NOW);

describe("liveLine", () => {
  it.each<[string, Partial<LiveAttempt>, string]>([
    ["a recent call", {}, "Working · 6 min · last model call 20 s ago · $0.42 so far"],
    [
      "a long silence",
      { last_request_at: ago(4 * 60) },
      "Working · 6 min · no model call for 4 min · $0.42 so far",
    ],
    [
      "a call in flight",
      { calling: true },
      "Working · 6 min · model call in progress · $0.42 so far",
    ],
    [
      "a long call",
      { calling: true, last_request_at: ago(5 * 60) },
      "Working · 6 min · one model call running for 5 min · $0.42 so far",
    ],
    [
      "no call yet",
      { last_request_at: null, spent_usd: "0.000000000" },
      "Working · 6 min · no model call yet · $0.00 so far",
    ],
    [
      "a plan",
      { step: "planning" },
      "Planning the split · 6 min · last model call 20 s ago · $0.42 so far",
    ],
    [
      "a review",
      { step: "reviewing" },
      "Reviewing the change · 6 min · last model call 20 s ago · $0.42 so far",
    ],
    ["a stale record", { stale: true, at: ago(2 * 60) }, "No update for 2 min."],
  ])("says %s", (_, changes, text) => {
    expect(line(changes)).toBe(text);
  });

  it("says nothing without a record, or with one about an earlier attempt", () => {
    expect(liveLine(task("running", "running"), [], NOW)).toBeNull();
    expect(liveLine(task("running", "running", 2), [ENTRY], NOW)).toBeNull();
    expect(liveLine(task("running", "running"), [{ ...ENTRY, task_id: "cli" }], NOW)).toBeNull();
  });

  it("says only that checks are awaited once the attempt is handed in", () => {
    expect(liveLine(task("verifying", "submitted"), [ENTRY], NOW)).toBe("Waiting on checks.");
  });

  it("writes spans in seconds, minutes and hours", () => {
    expect([59, 60, 3600, 3900].map((seconds) => span(seconds * 1000))).toEqual([
      "59 s",
      "1 min",
      "1 h",
      "1 h 5 min",
    ]);
  });
});

describe("lenientLive", () => {
  it("keeps what it can read and leaves out the rest", () => {
    expect(lenientLive(undefined)).toEqual([]);
    expect(lenientLive([ENTRY, { ...ENTRY, step: "dreaming" }, { task_id: "api" }])).toEqual([
      ENTRY,
    ]);
  });
});

describe("liveActivity", () => {
  const diff = {
    files: 4,
    added: 120,
    removed: 35,
    paths: [
      { path: "src/app.ts", added: 100, removed: 30 },
      { path: "logo.png", added: null, removed: null },
    ],
  };
  const calls = [
    { kind: "run", text: "ran npm test" },
    { kind: "read", text: "read src/app.ts" },
  ];
  const activity = (changes: Partial<LiveAttempt> = {}) =>
    liveActivity(task("running", "running"), [{ ...ENTRY, diff, calls, ...changes }]);

  it("says what has changed and the latest call, and keeps the rest for the fold", () => {
    expect(activity()).toEqual({
      rows: ["4 files changed, +120 −35", "ran npm test"],
      paths: ["src/app.ts +100 −30", "logo.png, binary"],
      calls: ["ran npm test", "read src/app.ts"],
    });
  });

  it("marks what a quiet worker said as the last it was heard", () => {
    expect(activity({ stale: true })?.rows).toEqual([
      "Last heard: 4 files changed, +120 −35",
      "Last heard: ran npm test",
    ]);
  });

  it("keeps both rows for a working attempt, and counts one file as one", () => {
    const one = { files: 1, added: 2, removed: 0, paths: [] };
    expect(liveActivity(task("running", "running"), [{ ...ENTRY, diff: one }])?.rows).toEqual([
      "1 file changed, +2 −0",
      "No action yet",
    ]);
    expect(liveActivity(task("running", "running"), [{ ...ENTRY, calls }])?.rows).toEqual([
      "Changes not counted yet",
      "ran npm test",
    ]);
    const reviewing = { ...ENTRY, step: "reviewing" as const, calls };
    expect(liveActivity(task("running", "running"), [reviewing])?.rows).toEqual(["ran npm test"]);
    const none = { files: 0, added: 0, removed: 0, paths: [] };
    expect(liveActivity(task("running", "running"), [{ ...ENTRY, diff: none }])?.rows).toEqual([
      "No files changed yet",
      "No action yet",
    ]);
  });

  it("says nothing for an older worker, an earlier attempt or one being checked", () => {
    expect(liveActivity(task("running", "running"), [ENTRY])).toBeNull();
    expect(liveActivity(task("running", "running", 2), [{ ...ENTRY, diff, calls }])).toBeNull();
    expect(liveActivity(task("verifying", "submitted"), [{ ...ENTRY, diff, calls }])).toBeNull();
  });

  it("keeps the status when the API sends a part in an unknown shape", () => {
    const bad = [{ ...ENTRY, diff: { files: "4" }, calls: [{ kind: "run" }] }];
    expect(lenientLive(bad)).toEqual([ENTRY]);
    expect(lenientLive([{ ...ENTRY, diff, calls }])).toEqual([{ ...ENTRY, diff, calls }]);
  });
});
