import { describe, expect, it } from "vitest";
import type { RunEstimate, TaskEstimate } from "../api/types.ts";
import { chanceText, rangeText, sourceText, taskEstimateText } from "./estimate.ts";

const TASK: TaskEstimate = {
  id: "api",
  history: 6,
  low_usd: "0.20",
  high_usd: "0.50",
  budget_usd: "1.00",
  pass_chance: 0.8,
};
const ESTIMATE: RunEstimate = {
  min_history: 5,
  runs_read: 12,
  as_of: "2026-12-12",
  advice: { model: "jev-1.14.0", wording_version: "1", asked_at: "2026-12-12T10:00:00Z" },
  advice_note: null,
  tasks: [TASK],
};

describe("taskEstimateText", () => {
  it("gives the chance of passing, then the cost range", () => {
    expect(taskEstimateText(TASK, ESTIMATE)).toBe(
      "80% chance of passing · likely $0.20 to $0.50 of $1.00 budget",
    );
  });

  it("gives the range alone for a task nobody asked about", () => {
    expect(taskEstimateText({ ...TASK, pass_chance: null }, ESTIMATE)).toBe(
      "likely $0.20 to $0.50 of $1.00 budget",
    );
  });

  it("says how short the history is when there is no range", () => {
    const bare = { ...TASK, low_usd: null, high_usd: null, history: 2 };
    expect(rangeText(bare, ESTIMATE)).toBe("no cost history (2 of 5 past tasks)");
  });

  it("rounds the chance to a whole percent", () => {
    expect(chanceText({ ...TASK, pass_chance: 0.256 })).toBe("26% chance of passing");
    expect(chanceText({ ...TASK, pass_chance: 0 })).toBe("0% chance of passing");
    expect(chanceText({ ...TASK, pass_chance: null })).toBeNull();
  });
});

describe("sourceText", () => {
  it("names the model and the day, and says the chances are not measured", () => {
    expect(sourceText(ESTIMATE)).toBe(
      "Chances of passing are estimates from jev-1.14.0 (wording version 1), asked 2026-12-12. They are not measured.",
    );
  });

  it("gives the reason when the service said nothing", () => {
    const none = {
      ...ESTIMATE,
      advice: null,
      advice_note: "not asked: the repository is not on the list",
    };
    expect(sourceText(none)).toBe(
      "No chance of passing: not asked: the repository is not on the list.",
    );
  });

  it("says nothing for an estimate made without asking", () => {
    expect(sourceText({ ...ESTIMATE, advice: null })).toBeNull();
  });
});
