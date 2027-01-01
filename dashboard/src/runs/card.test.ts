import { describe, expect, it } from "vitest";
import type { RunItem, RunState, RunSummary } from "../api/types.ts";
import { cardText } from "./card.ts";

const NOW = Date.parse("2026-11-26T12:00:00Z");

function item(state: RunState, summary: RunSummary | null): RunItem {
  return {
    summary,
    run: {
      run_id: "0123456789abcdef",
      project_id: "demo",
      repository: "o/r",
      source_commit: "a".repeat(40),
      target_branch: "main",
      budget_total_usd: "1.00",
      state,
      version: 1,
      submitted_at: "2026-11-26T10:00:00Z",
      updated_at: "2026-11-26T11:00:00Z",
      deadline_at: "2026-11-26T20:00:00Z",
    },
  };
}

function summary(over: Partial<RunSummary> = {}): RunSummary {
  return {
    run_id: "0123456789abcdef",
    tasks: {
      pending: 0,
      ready: 0,
      running: 0,
      verifying: 0,
      blocked: 1,
      splitting: 0,
      accepted: 1,
      failed: 0,
      cancelled: 0,
    },
    attempts: 2,
    settled_usd: "0.22",
    blocker: "blocked: parse-weeks",
    updated_at: "2026-11-26T11:00:00Z",
    ...over,
  };
}

describe("cardText", () => {
  it("is the card as it was for a run with no summary: no counts, no blocker, no bar", () => {
    for (const state of ["needs_input", "running", "merged"] as const) {
      const text = cardText(item(state, null), NOW);
      expect(text.counts).toBeNull();
      expect(text.blocker).toBeNull();
      expect(text.bar).toBeNull();
      expect(text.money).toBe("$1.00 run budget");
    }
  });

  it("says a lately failed run failed, in place of the summary's blocker", () => {
    for (const held of [null, summary()]) {
      expect(cardText(item("failed", held), NOW).blocker).toBe(
        "This run failed. Open it to see why.",
      );
    }
    expect(cardText(item("failed", summary()), NOW + 4 * 86_400_000).blocker).toBe(
      "blocked: parse-weeks",
    );
  });

  it("says deadline for a run that is going and updated for one that is over", () => {
    expect(cardText(item("running", null), NOW).when).toBe("deadline in 8 h");
    expect(cardText(item("failed", null), NOW).when).toBe("updated 1 h ago");
  });

  it("shows counts, spend against the budget, the blocker, and a bar from a summary", () => {
    const text = cardText(item("needs_input", summary()), NOW);
    expect(text.counts).toBe("1 of 2 tasks accepted, 1 blocked");
    expect(text.money).toBe("$0.22 of $1.00");
    expect(text.blocker).toBe("blocked: parse-weeks");
    expect(text.bar).toEqual({ percent: 22, over: false });
  });

  it("shows no blocker line for an empty or missing blocker", () => {
    expect(cardText(item("needs_input", summary({ blocker: "" })), NOW).blocker).toBeNull();
    expect(cardText(item("merged", summary({ blocker: null })), NOW).blocker).toBeNull();
  });

  it("marks a bar past the budget, and holds it at full width", () => {
    const text = cardText(item("needs_input", summary({ settled_usd: "1.50" })), NOW);
    expect(text.bar).toEqual({ percent: 100, over: true });
    expect(text.money).toBe("$1.50 of $1.00");
  });

  const busy = summary({ tasks: { ...summary().tasks, running: 3, blocked: 0, accepted: 0 } });

  it("says what a running run has spent in the run page's sentence", () => {
    const held = { ...item("running", busy), live: { spent_usd: "1.26", stale: false } };
    const text = cardText(held, NOW);
    expect(text.money).toBe("Spent $1.48 of the $1.00 budget so far.");
    expect(text.bar).toEqual({ percent: 100, over: true });
  });

  it("says at least when the API says a figure is stale", () => {
    const held = { ...item("running", busy), live: { spent_usd: "0.26", stale: true } };
    expect(cardText(held, NOW).money).toBe("Spent at least $0.48 of the $1.00 budget so far.");
  });

  it("counts a review under way while its task is verifying", () => {
    const checking = summary({ tasks: { ...summary().tasks, verifying: 1 } });
    const read = { ...item("running", checking), live: { spent_usd: "0.42", stale: false } };
    expect(cardText(read, NOW).money).toBe("Spent $0.64 of the $1.00 budget so far.");
    expect(cardText(item("running", checking), NOW).money).toBe("$0.22 of $1.00");
  });

  it("keeps the short line for a busy run the API did not read", () => {
    expect(cardText(item("running", busy), NOW).money).toBe("$0.22 of $1.00");
  });

  it("uses the sentence for a running run with no attempt under way", () => {
    expect(cardText(item("running", summary()), NOW).money).toBe(
      "Spent $0.22 of the $1.00 budget so far.",
    );
  });

  it("leaves a finished run's card as it was", () => {
    const held = { ...item("merged", summary()), live: { spent_usd: "0.50", stale: true } };
    expect(cardText(held, NOW).money).toBe("$0.22 of $1.00");
  });
});
