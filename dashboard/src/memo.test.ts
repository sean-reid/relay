import { beforeEach, describe, expect, it } from "vitest";
import { forgetAll, memo } from "./memo.ts";

describe("memo", () => {
  beforeEach(forgetAll);

  it("returns what was remembered for the same owner and key", () => {
    const budget = memo<{ n: number }>("budget");
    budget.remember("a@example.com", { n: 1 }, "2026-11");
    expect(budget.recall("a@example.com", "2026-11")).toEqual({ n: 1 });
  });

  it("keeps owners, keys and names apart", () => {
    const budget = memo<number>("budget");
    budget.remember("a@example.com", 1, "2026-11");
    expect(budget.recall("b@example.com", "2026-11")).toBeUndefined();
    expect(budget.recall("a@example.com", "2026-10")).toBeUndefined();
    expect(memo<number>("runs").recall("a@example.com", "2026-11")).toBeUndefined();
  });

  it("forgets everything", () => {
    const runs = memo<number>("runs");
    runs.remember("a@example.com", 1);
    forgetAll();
    expect(runs.recall("a@example.com")).toBeUndefined();
  });
});
