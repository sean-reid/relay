import { describe, expect, it } from "vitest";
import type { AttemptRecord } from "../api/types.ts";
import { attemptWho, blockerText, checkText, repeatsBlocker } from "./run-parts.ts";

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

describe("attemptWho", () => {
  it("shows nothing about the rung on rung 0 or when the record has none", () => {
    expect(attemptWho(attempt(null, ""))).toEqual(["Attempt 1"]);
    expect(attemptWho({ ...attempt(null, ""), rung: 0, route_policy: "standard-code@1" })).toEqual([
      "Attempt 1",
    ]);
  });

  it("says it moved to a stronger model when the record has no policy", () => {
    expect(attemptWho({ ...attempt(null, ""), rung: 1 })).toEqual(["Attempt 1", "stronger model"]);
  });

  it("names the policy an escalated attempt ran under", () => {
    const found = { ...attempt(null, ""), rung: 1, route_policy: "top-code@1" };
    expect(attemptWho(found)).toEqual(["Attempt 1", "moved up to top-code@1"]);
  });
});

describe("checkText", () => {
  it("names the outcome of a check that ran", () => {
    expect(checkText({ check_id: "proof-kernel", outcome: "passed", detail: "" })).toBe(
      "proof-kernel passed",
    );
  });

  it("names the attempt a passed check was taken from", () => {
    const detail = "reused from attempt one-1: every input is unchanged";
    expect(checkText({ check_id: "proof-kernel", outcome: "passed", detail })).toBe(
      "proof-kernel passed (reused from attempt one-1)",
    );
  });

  it("leaves another detail out", () => {
    expect(checkText({ check_id: "unit", outcome: "failed", detail: "2 errors" })).toBe(
      "unit failed",
    );
  });
});

describe("blockerText", () => {
  it("calls the blocker of a ready task waiting and any other blocked", () => {
    const why = "the host stopped before the attempt finished";
    expect(blockerText({ state: "ready", blocker: why })).toBe(`Waiting: ${why}`);
    expect(blockerText({ state: "blocked", blocker: why })).toBe(`Blocked: ${why}`);
  });
});
