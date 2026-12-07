import { ApiError } from "../api/client.ts";
import type { RunDetail } from "../api/types.ts";

export type PublishView =
  | { kind: "none" }
  | { kind: "ready" }
  | { kind: "pending"; requestedAt: string }
  | { kind: "failed"; problem: string; attemptedAt: string | null }
  | { kind: "opened"; problem: string };

/** How a request's problem begins when a pull request may be left on a run that ended. The
 * Python side writes these in relay_domain.publishing; fixtures/late-problems.json holds both. */
export const LATE_PREFIXES = [
  "A pull request is open at ",
  "A pull request was merged at ",
  "I couldn't check GitHub for a pull request of this run.",
];

/** What the State card offers for a run: nothing, the button, the wait, or the failure.
 * A request made at another run version counts as no request. */
export function publishView(detail: RunDetail): PublishView {
  const request = detail.publish_request;
  if (detail.run.state !== "publishing") {
    const problem = request?.problem ?? "";
    return LATE_PREFIXES.some((prefix) => problem.startsWith(prefix))
      ? { kind: "opened", problem }
      : { kind: "none" };
  }
  if (request === null || request.run_version !== detail.run.version) return { kind: "ready" };
  if (request.problem === null) return { kind: "pending", requestedAt: request.requested_at };
  return { kind: "failed", problem: request.problem, attemptedAt: request.attempted_at };
}

/** The branch publishing pushes, named from the run id the way `agentctl publish` names it. */
export function publishBranch(runId: string): string {
  return `relay/run-${runId.slice(0, 8)}`;
}

/** The words for assistive technology when the view changes, or null when nothing changed. */
export function announcement(
  before: PublishView | null,
  after: PublishView,
  opened: boolean,
): string | null {
  if (before === null || before.kind === after.kind) return null;
  switch (after.kind) {
    case "pending":
      return "Publishing requested.";
    case "failed":
      return `Publishing failed. ${after.problem}`;
    case "opened":
      return after.problem;
    case "none":
      if (before.kind === "ready") return null;
      return opened ? "The pull request is open." : "The run is no longer publishing.";
    case "ready":
      return null;
  }
}

const MOVED_CODES = new Set(["stale_version", "not_publishing"]);

/** These two conflicts mean the run moved since this page read it, so the page reloads it quietly. */
export function runMoved(error: unknown): boolean {
  return (
    error instanceof ApiError &&
    error.kind === "conflict" &&
    error.code !== null &&
    MOVED_CODES.has(error.code)
  );
}

/** A key held down repeats keydown, and on a button a repeated Enter would click again. */
export function swallowRepeat(event: { repeat: boolean; preventDefault(): void }): boolean {
  if (event.repeat) event.preventDefault();
  return event.repeat;
}
