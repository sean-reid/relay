import { describe, expect, it } from "vitest";
import type { Decision } from "../api/types.ts";
import { choice, filterDecisions, mergeDecisions, toneFor, words } from "./list.ts";

function decision(run: string, number: number, at: string, state = "accepted"): Decision {
  return {
    run_id: run,
    project_id: "demo",
    task_id: "api",
    attempt_id: `api-${number.toString()}`,
    number,
    state,
    route_policy: "standard-code@1",
    rung: 0,
    escalated_from: null,
    model: "sonnet",
    effort: "medium",
    chosen_by: "static_table",
    turns: 5,
    requests: 3,
    input_tokens: 10,
    output_tokens: 2,
    ledger_usd: "0.0792",
    detail: "",
    at,
  };
}

describe("mergeDecisions", () => {
  it("orders newest first across runs", () => {
    const merged = mergeDecisions(
      [decision("a", 1, "2026-11-26T10:00:00Z"), decision("b", 1, "2026-11-26T12:00:00Z")],
      [decision("c", 1, "2026-11-26T11:00:00Z")],
    );
    expect(merged.map((item) => item.run_id)).toEqual(["b", "c", "a"]);
  });

  it("keeps one entry per attempt and takes the fresh one", () => {
    const merged = mergeDecisions(
      [decision("a", 1, "2026-11-26T10:00:00Z", "rejected")],
      [decision("a", 1, "2026-11-26T09:00:00Z", "submitted")],
    );
    expect(merged.map((item) => item.state)).toEqual(["rejected"]);
  });

  it("breaks a tie by attempt so the order does not flicker", () => {
    const at = "2026-11-26T10:00:00Z";
    const forward = mergeDecisions([decision("a", 1, at), decision("a", 2, at)], []);
    const backward = mergeDecisions([decision("a", 2, at), decision("a", 1, at)], []);
    expect(forward.map((item) => item.number)).toEqual(backward.map((item) => item.number));
  });
});

describe("filterDecisions", () => {
  const items = [
    decision("a", 1, "2026-11-26T10:00:00Z", "rejected"),
    decision("a", 2, "2026-11-26T11:00:00Z", "accepted"),
  ];

  it("keeps everything for all and only rejected attempts for rejected", () => {
    expect(filterDecisions(items, "all")).toHaveLength(2);
    expect(filterDecisions(items, "rejected").map((item) => item.number)).toEqual([1]);
  });
});

describe("choice and labels", () => {
  it("joins model and effort, or is null without evidence", () => {
    expect(choice(decision("a", 1, "2026-11-26T10:00:00Z"))).toBe("sonnet · medium");
    expect(
      choice({ ...decision("a", 1, "2026-11-26T10:00:00Z"), model: null, effort: null }),
    ).toBeNull();
    expect(choice({ ...decision("a", 1, "2026-11-26T10:00:00Z"), effort: null })).toBe("sonnet");
  });

  it("gives every state a tone and a plain label", () => {
    expect(toneFor("accepted")).toBe("good");
    expect(toneFor("rejected")).toBe("bad");
    expect(toneFor("something_new")).toBe("idle");
    expect(words("timed_out")).toBe("timed out");
  });
});
