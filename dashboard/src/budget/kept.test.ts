import { describe, expect, it } from "vitest";
import { checkKept } from "./kept.ts";

const BUDGET = {
  month: "2026-11",
  limit_usd: "5.00",
  settled_usd: "0.0976",
  held_usd: "0.50",
  attempts: 3,
  accepted: 2,
  by_model: [{ model: "sonnet", settled_usd: "0.0976", held_usd: "0.50", attempts: 3 }],
  by_run: [
    { run_id: "r1", project_id: "demo", settled_usd: "0.0976", held_usd: "0.50", attempts: 3 },
  ],
  unusable: 0,
};
const NOW = 2_000_000;

describe("checkKept", () => {
  it("takes back a whole budget of the month that was kept in the past", () => {
    expect(checkKept({ budget: BUDGET, at: NOW - 1 }, "2026-11", NOW)).toEqual({
      budget: BUDGET,
      at: NOW - 1,
    });
  });

  it.each([
    ["null", null],
    ["a string", "text"],
    ["no time", { budget: BUDGET }],
    ["a time that is text", { budget: BUDGET, at: "1" }],
    ["a time in the future", { budget: BUDGET, at: NOW + 1 }],
    ["a time that is not finite", { budget: BUDGET, at: Number.NaN }],
    ["no budget", { at: 1 }],
    ["a bad by_run", { budget: { ...BUDGET, by_run: [{ run_id: "r1" }] }, at: 1 }],
    ["a by_run that is not a list", { budget: { ...BUDGET, by_run: {} }, at: 1 }],
    ["another month", { budget: { ...BUDGET, month: "2026-10" }, at: 1 }],
  ])("refuses %s", (_name, saved) => {
    expect(() => checkKept(saved, "2026-11", NOW)).toThrow();
  });
});
