import { ApiError } from "../api/client.ts";
import type { Controlled, StoreControl } from "../api/types.ts";
import { relativeTime } from "../format.ts";

export type ControlView =
  | { kind: "none" }
  | { kind: "damaged" }
  | { kind: "live" }
  | { kind: "pause-asked"; requestedAt: string; running: boolean }
  | { kind: "paused" }
  | { kind: "resume-asked"; requestedAt: string }
  | { kind: "cancel-asked"; requestedAt: string };

const ENDED = new Set(["merged", "completed_with_pr", "incomplete", "failed", "cancelled"]);

/** What the State card offers for a run: its buttons, or the request that has not been applied yet. */
export function controlView(detail: Controlled): ControlView {
  const { state } = detail.run;
  if (ENDED.has(state)) return { kind: "none" };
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

export type StoreView =
  | { kind: "none" }
  | { kind: "open" }
  | { kind: "held"; since: string }
  | { kind: "month"; since: string };

/** Whether every run is held, and by whom. A switch the page could not read shows nothing. Only
 * the month-limit actor reads as the month's hold: any other pause keeps its way out. */
export function storeView(control: StoreControl | null): StoreView {
  if (control === null) return { kind: "none" };
  if (!control.paused) return { kind: "open" };
  const { kind, id } = control.changed_by;
  const month = kind === "controller" && id === "month-limit";
  return { kind: month ? "month" : "held", since: control.changed_at };
}

export function heldLine(since: string, now: number): string {
  return `Everything was paused ${relativeTime(since, now)}. No run starts new work until you resume.`;
}

const MONTHS = [
  "January",
  "February",
  "March",
  "April",
  "May",
  "June",
  "July",
  "August",
  "September",
  "October",
  "November",
  "December",
];

/** The UTC month of a timestamp, written out, such as "November 2026". */
export function monthName(stamp: string): string | null {
  const at = new Date(stamp);
  const month = MONTHS[at.getUTCMonth()];
  return month === undefined ? null : `${month} ${at.getUTCFullYear()}`;
}

export function monthLine(since: string, now: number): string {
  const month = monthName(since);
  if (month !== null && monthName(new Date(now).toISOString()) !== month) {
    return `The model spending limit for ${month} was reached and the month has turned. The loop lifts this pause on its next check if the limit funds a request, and otherwise keeps it until the loop is started again with a larger limit. Finished work is still published.`;
  }
  return `The model spending limit${month === null ? "" : ` for ${month}`} is reached. No run starts new work until next month, or until the loop is started again with a larger limit. Finished work is still published.`;
}

/** The banner sentence for a held store, or null when nothing is held. */
export function holdLine(view: StoreView, now: number): string | null {
  if (view.kind === "held") return heldLine(view.since, now);
  return view.kind === "month" ? monthLine(view.since, now) : null;
}

export function storeAnnouncement(before: StoreView | null, after: StoreView): string | null {
  if (before === null || before.kind === "none" || before.kind === after.kind) return null;
  switch (after.kind) {
    case "held":
      return "Everything is paused.";
    case "month":
      return "The spending limit for the month is reached.";
    case "open":
      return "Runs may work again.";
    case "none":
      return null;
  }
}
