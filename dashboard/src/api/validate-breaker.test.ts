import { afterEach, describe, expect, it, vi } from "vitest";
import { runDetail } from "./validate.ts";

const RUN = {
  run_id: "r-12345678",
  project_id: "p",
  repository: "o/r",
  source_commit: "a".repeat(40),
  target_branch: "main",
  budget_total_usd: "6.00",
  state: "publishing",
  submitted_at: "2026-11-26T10:00:00Z",
  updated_at: "2026-11-26T10:00:00Z",
  deadline_at: "2026-11-26T20:00:00Z",
};
const BREAKER = {
  ended: "capped",
  spent_usd: "0.31",
  spent_up_to: true,
  probes: [
    {
      finding: "broke",
      reproduced: true,
      exit_status: 1,
      command: "pytest -k edge",
      detail: "It fails on an empty list.",
    },
    {
      finding: "special_cased",
      reproduced: null,
      exit_status: null,
      command: null,
      detail: null,
    },
  ],
};

function detail(extra: Record<string, unknown>): unknown {
  return {
    run: RUN,
    tasks: [],
    candidate: null,
    pull_request: null,
    publish_request: null,
    control: null,
    control_damaged: false,
    questions: [],
    damaged: [],
    ...extra,
  };
}

afterEach(() => {
  vi.restoreAllMocks();
});

describe("a run's breaker record", () => {
  it("reads what the API sends, text held back included", () => {
    const found = runDetail(detail({ breaker: BREAKER }));
    expect(found.breaker).toEqual(BREAKER);
    expect(found.breaker_damaged).toBe(false);
  });

  it("is null when the API sends none", () => {
    const found = runDetail(detail({}));
    expect(found.breaker).toBeNull();
    expect(found.breaker_damaged).toBe(false);
  });

  it("reads the flag for a record the API could not read", () => {
    const found = runDetail(detail({ breaker: { damaged: true } }));
    expect(found.breaker).toBeNull();
    expect(found.breaker_damaged).toBe(true);
  });

  it("is dropped, with a warning, when it is in a shape this page does not know", () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    const odd = [
      { ...BREAKER, ended: "exploded" },
      { ...BREAKER, spent_usd: 3 },
      { ...BREAKER, probes: [{ ...BREAKER.probes[0], finding: "gloated" }] },
      { ...BREAKER, probes: [{ ...BREAKER.probes[0], reproduced: "yes" }] },
      { ...BREAKER, probes: [{ ...BREAKER.probes[0], command: 7 }] },
      { ...BREAKER, probes: "none" },
      { ...BREAKER, probes: ["none"] },
      { ...BREAKER, probes: [{ ...BREAKER.probes[0], exit_status: 1.5 }] },
      { ...BREAKER, spent_usd: "abc" },
      { ...BREAKER, spent_up_to: "yes" },
    ];
    for (const breaker of odd) {
      const found = runDetail(detail({ breaker }));
      expect(found.breaker).toBeNull();
      expect(found.breaker_damaged).toBe(false);
    }
    expect(warn).toHaveBeenCalledTimes(odd.length);
  });
});
