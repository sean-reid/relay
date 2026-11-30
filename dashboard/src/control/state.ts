import { ApiError } from "../api/client.ts";
import type { RunDetail, StoreControl } from "../api/types.ts";
import { relativeTime } from "../format.ts";

export type ControlView =
  | { kind: "none" }
  | { kind: "damaged" }
  | { kind: "live" }
  | { kind: "pause-asked"; requestedAt: string; running: boolean }
  | { kind: "paused" }
  | { kind: "resume-asked"; requestedAt: string }
  | { kind: "cancel-asked"; requestedAt: string };

const LIVE = new Set(["queued", "running", "verifying", "publishing", "needs_input"]);

/** What the State card offers for a run: its buttons, or the request that has not been applied yet. */
export function controlView(detail: RunDetail): ControlView {
  const { state } = detail.run;
  if (state !== "paused" && !LIVE.has(state)) return { kind: "none" };
  if (detail.control_damaged) return { kind: "damaged" };
  const asked = detail.control;
  const settled: ControlView = state === "paused" ? { kind: "paused" } : { kind: "live" };
  if (asked === null || !asked.pending) return settled;
  switch (asked.wanted) {
    case "cancelled":
      return { kind: "cancel-asked", requestedAt: asked.requested_at };
    case "paused":
      return { kind: "pause-asked", requestedAt: asked.requested_at, running: state === "running" };
    case "running":
      return { kind: "resume-asked", requestedAt: asked.requested_at };
  }
}

/** The words for assistive technology when the view changes, or null when nothing changed. */
export function controlAnnouncement(
  before: ControlView | null,
  after: ControlView,
  runState: string,
): string | null {
  if (before === null || before.kind === after.kind) return null;
  switch (after.kind) {
    case "pause-asked":
      return "Pause requested.";
    case "resume-asked":
      return "Resume requested.";
    case "cancel-asked":
      return "Cancel requested.";
    case "paused":
      return before.kind === "pause-asked" ? "The run is paused." : null;
    case "live":
      if (before.kind === "resume-asked") return "The run resumed.";
      return before.kind === "pause-asked" ? "Resume requested." : null;
    case "none":
      return before.kind === "cancel-asked" && runState === "cancelled"
        ? "The run is cancelled."
        : null;
    case "damaged":
      return null;
  }
}

const MOVED_CODES = new Set(["run_finished", "cancelling", "not_paused"]);

/** These conflicts mean the run moved since this page read it, so the page reloads it quietly. */
export function controlMoved(error: unknown): boolean {
  return (
    error instanceof ApiError &&
    error.kind === "conflict" &&
    error.code !== null &&
    MOVED_CODES.has(error.code)
  );
}

export type StoreView = { kind: "none" } | { kind: "open" } | { kind: "held"; since: string };

/** Whether every run is held. A switch the page could not read shows nothing. */
export function storeView(control: StoreControl | null): StoreView {
  if (control === null) return { kind: "none" };
  return control.paused ? { kind: "held", since: control.changed_at } : { kind: "open" };
}

export function heldLine(since: string, now: number): string {
  return `Everything is paused ${relativeTime(since, now)}. No run starts new work until you resume.`;
}

export function storeAnnouncement(before: StoreView | null, after: StoreView): string | null {
  if (before === null || before.kind === after.kind) return null;
  if (after.kind === "held" && before.kind === "open") return "Everything is paused.";
  if (after.kind === "open" && before.kind === "held") return "Runs may work again.";
  return null;
}
