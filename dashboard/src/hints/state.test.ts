import { describe, expect, it } from "vitest";
import type { Hint, RunTask } from "../api/types.ts";
import { ApiError } from "../api/client.ts";
import {
  canSend,
  countLine,
  deliveryLine,
  MAX_HINT,
  refusalOf,
  takesHints,
  verdict,
} from "./state.ts";

const hint: Hint = {
  hint_id: "h-000000000001",
  run_id: "r",
  task_id: "api",
  text: "look in the lexer",
  given_by: { kind: "owner", id: "o" },
  given_at: "2026-11-27T10:00:00Z",
  delivered_to: null,
  delivered_at: null,
  version: 0,
};
const NOW = Date.parse("2026-11-27T10:10:00Z");

function task(state: string | null): RunTask {
  return { id: "api", record: state === null ? null : { state } } as unknown as RunTask;
}

describe("takesHints", () => {
  it.each(["pending", "ready", "running", "verifying", "blocked"])("%s takes them", (state) => {
    expect(takesHints(task(state), "running")).toBe(true);
  });
  it("takes them before the task has a record", () => {
    expect(takesHints(task(null), "queued")).toBe(true);
  });
  it.each(["accepted", "failed", "cancelled", "splitting"])("%s does not", (state) => {
    expect(takesHints(task(state), "running")).toBe(false);
  });
  it.each(["merged", "completed_with_pr", "incomplete", "failed", "cancelled"])(
    "a %s run does not",
    (state) => {
      expect(takesHints(task("running"), state)).toBe(false);
    },
  );
  it("takes them while the run waits on an answer or is paused", () => {
    expect(takesHints(task("blocked"), "needs_input")).toBe(true);
    expect(takesHints(task("ready"), "paused")).toBe(true);
  });
});

describe("what can be sent", () => {
  it("refuses blank text and text over the limit, counting characters not units", () => {
    expect(verdict("  ")).toBe("empty");
    expect(verdict("x".repeat(MAX_HINT))).toBe("ok");
    expect(verdict("x".repeat(MAX_HINT + 1))).toBe("long");
    expect(verdict("\u{1F600}".repeat(MAX_HINT))).toBe("ok");
    expect(canSend("go")).toBe(true);
    expect(canSend("")).toBe(false);
  });
  it("shows the count only near the limit", () => {
    expect(countLine("short")).toBeNull();
    expect(countLine("x".repeat(950))).toBe("950 of 1,000");
    expect(countLine("x".repeat(1003))).toBe("1,003 of 1,000, 3 too many");
  });
});

describe("deliveryLine", () => {
  it("names the attempt and when", () => {
    const sent = { ...hint, delivered_to: "api-2", delivered_at: "2026-11-27T10:05:00Z" };
    expect(deliveryLine(sent, true, NOW)).toBe("Delivered to attempt 2 5 min ago");
  });
  it("says a waiting hint goes into the next attempt", () => {
    expect(deliveryLine(hint, true, NOW)).toBe("Not delivered yet. It goes into the next attempt.");
  });
  it("says a hint the task never took was not delivered", () => {
    expect(deliveryLine(hint, false, NOW)).toBe(
      "Never delivered. The task finished before another attempt started.",
    );
  });
});

describe("refusalOf", () => {
  it("passes on the words of a refusal and leaves other failures to the notice", () => {
    expect(
      refusalOf(new ApiError("conflict", 409, "Task api is failed.", "task_not_running")),
    ).toBe("Task api is failed.");
    expect(refusalOf(new ApiError("server", 422, "A hint is at most 1000.", "hint_too_long"))).toBe(
      "A hint is at most 1000.",
    );
    expect(refusalOf(new ApiError("server", 500, "boom"))).toBeNull();
    expect(refusalOf(new Error("x"))).toBeNull();
  });
});
