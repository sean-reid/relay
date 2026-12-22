import type { AttemptReview, ReviewFinding } from "../api/types.ts";

export const CHANGE_LEVEL = "change, reviewed on acceptance";

/** One finding as a line: where it is, then what is wrong. */
export function findingText(finding: ReviewFinding): string {
  const range =
    finding.end_line != null && finding.end_line !== finding.line
      ? `${finding.line}-${finding.end_line}`
      : `${finding.line}`;
  return `${finding.file}:${range}: ${finding.problem}`;
}

/** What a review attempt said, in one line. */
export function reviewText(review: AttemptReview): string {
  const by = review.reviewer_model ? ` by ${review.reviewer_model}` : "";
  const head = `Review of ${review.subject}${by}`;
  const verdict = review.verdict;
  if (verdict === null) return `${head}: no verdict`;
  if (verdict.verdict === "approve") return `${head}: approved`;
  const count = verdict.findings.length;
  return `${head}: rejected, ${count} ${count === 1 ? "finding" : "findings"}`;
}

/** The findings of a rejection, one line each. */
export function reviewFindings(review: AttemptReview): string[] {
  const found = review.verdict?.findings;
  return Array.isArray(found) ? found.map(findingText) : [];
}
