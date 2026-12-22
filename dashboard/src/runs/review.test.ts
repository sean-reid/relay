import { describe, expect, it } from "vitest";
import type { AttemptReview } from "../api/types.ts";
import { findingText, reviewFindings, reviewText } from "./review.ts";

const FINDING = { file: "src/api.txt", line: 3, problem: "It drops the last row." };

function review(verdict: AttemptReview["verdict"]): AttemptReview {
  return {
    subject: "api-1",
    candidate: "a".repeat(40),
    reviewer_model: "claude-opus-5-5",
    verdict,
  };
}

describe("findingText", () => {
  it("names the line, and the range when it has one", () => {
    expect(findingText(FINDING)).toBe("src/api.txt:3: It drops the last row.");
    expect(findingText({ ...FINDING, end_line: 5 })).toBe(
      "src/api.txt:3-5: It drops the last row.",
    );
    expect(findingText({ ...FINDING, end_line: 3 })).toBe("src/api.txt:3: It drops the last row.");
  });
});

describe("reviewText", () => {
  it("says what the review decided and by which model", () => {
    expect(reviewText(review({ verdict: "approve", findings: [] }))).toBe(
      "Review of api-1 by claude-opus-5-5: approved",
    );
    expect(reviewText(review({ verdict: "reject", findings: [FINDING] }))).toBe(
      "Review of api-1 by claude-opus-5-5: rejected, 1 finding",
    );
    expect(reviewText(review({ verdict: "reject", findings: [FINDING, FINDING] }))).toBe(
      "Review of api-1 by claude-opus-5-5: rejected, 2 findings",
    );
  });

  it("says so when no verdict arrived", () => {
    expect(reviewText({ ...review(null), reviewer_model: null })).toBe(
      "Review of api-1: no verdict",
    );
  });
});

describe("reviewFindings", () => {
  it("lists the findings of a rejection and nothing for an approval or no verdict", () => {
    expect(reviewFindings(review({ verdict: "reject", findings: [FINDING] }))).toEqual([
      "src/api.txt:3: It drops the last row.",
    ]);
    expect(reviewFindings(review({ verdict: "approve", findings: [] }))).toEqual([]);
    expect(reviewFindings(review(null))).toEqual([]);
  });
});
