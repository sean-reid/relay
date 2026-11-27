import { describe, expect, it } from "vitest";
import type { AttemptRecord } from "../api/types.ts";
import { repeatsBlocker } from "./run-parts.ts";

function attempt(category: string | null, detail: string): AttemptRecord {
  return {
    attempt_id: "api-1",
    number: 1,
    state: "rejected",
    failure_category: category,
    detail,
    checks: [],
  };
}

describe("repeatsBlocker", () => {
  const blocker = "the worker needs the owner: the brief and the tests disagree";

  it("sees the same sentence, with or without the category prefix", () => {
    expect(repeatsBlocker(attempt("semantic", blocker), blocker)).toBe(true);
    expect(repeatsBlocker(attempt("semantic", `semantic: ${blocker}`), blocker)).toBe(true);
    expect(repeatsBlocker(attempt("semantic", blocker), `semantic: ${blocker}`)).toBe(true);
  });

  it("keeps a detail that says something else", () => {
    expect(repeatsBlocker(attempt("semantic", "pytest failed: 2 errors"), blocker)).toBe(false);
  });

  it("keeps a detail when the task has no blocker, and has nothing to repeat when empty", () => {
    expect(repeatsBlocker(attempt("semantic", "pytest failed"), "")).toBe(false);
    expect(repeatsBlocker(attempt("semantic", ""), blocker)).toBe(false);
  });
});
