import { describe, expect, it } from "vitest";
import { budget, decisionPage, MalformedError } from "./validate.ts";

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
    { run_id: "r2", project_id: null, settled_usd: "0.00", held_usd: "0.00", attempts: 0 },
  ],
  unusable: 0,
};

const DECISION = {
  run_id: "r1",
  project_id: "demo",
  task_id: "api",
  attempt_id: "api-1",
  number: 1,
  state: "accepted",
  route_policy: "standard-code@1",
  model: null,
  effort: null,
  chosen_by: "static_table",
  turns: null,
  requests: null,
  input_tokens: null,
  output_tokens: null,
  ledger_usd: null,
  detail: "",
  at: "2026-11-26T10:00:00Z",
};

describe("budget", () => {
  it("accepts the documented shape, with or without a limit", () => {
    expect(budget(BUDGET)).toEqual(BUDGET);
    expect(budget({ ...BUDGET, limit_usd: null }).limit_usd).toBeNull();
  });

  it.each([
    ["a non-object", "nope"],
    ["a month that is not YYYY-MM", { ...BUDGET, month: "2026-13" }],
    ["money that is a number", { ...BUDGET, settled_usd: 0.1 }],
    ["money with one decimal place", { ...BUDGET, held_usd: "0.5" }],
    ["a negative count", { ...BUDGET, attempts: -1 }],
    ["a fractional count", { ...BUDGET, accepted: 1.5 }],
    ["a missing unusable count", { ...BUDGET, unusable: undefined }],
    [
      "a model row without a name",
      { ...BUDGET, by_model: [{ settled_usd: "0.00", held_usd: "0.00", attempts: 1 }] },
    ],
    ["by_run that is not a list", { ...BUDGET, by_run: {} }],
    ["a limit that is not money", { ...BUDGET, limit_usd: "lots" }],
  ])("refuses %s", (_name, body) => {
    expect(() => budget(body)).toThrow(MalformedError);
  });
});

describe("decisionPage", () => {
  it("accepts attempts with and without evidence", () => {
    const page = decisionPage({
      items: [
        DECISION,
        { ...DECISION, model: "sonnet", effort: "high", turns: 4, ledger_usd: "0.50" },
      ],
      next: "cursor",
    });
    expect(page.items).toHaveLength(2);
    expect(page.next).toBe("cursor");
  });

  it.each([
    ["items that are not a list", { items: "x", next: null }],
    ["a next that is a number", { items: [], next: 3 }],
    ["a state that is not text", { items: [{ ...DECISION, state: 3 }], next: null }],
    ["a turn count that is text", { items: [{ ...DECISION, turns: "5" }], next: null }],
    ["a cost that is a float", { items: [{ ...DECISION, ledger_usd: 0.5 }], next: null }],
    ["a missing detail", { items: [{ ...DECISION, detail: undefined }], next: null }],
  ])("refuses %s", (_name, body) => {
    expect(() => decisionPage(body)).toThrow(MalformedError);
  });
});
