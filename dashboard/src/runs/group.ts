import type { RunItem, RunRecord, RunState } from "../api/types.ts";

export type GroupId = "needs_you" | "active" | "finished";
export type Tone = "warn" | "info" | "good" | "bad" | "idle";

export interface Pill {
  label: string;
  tone: Tone;
}

export const GROUP_TITLES: Record<GroupId, string> = {
  needs_you: "Needs you",
  active: "Active",
  finished: "Finished",
};

export const GROUP_ORDER: GroupId[] = ["needs_you", "active", "finished"];

const GROUPS: Record<RunState, GroupId> = {
  needs_input: "needs_you",
  publishing: "needs_you",
  paused: "needs_you",
  draft: "active",
  preflight: "active",
  ready: "active",
  queued: "active",
  running: "active",
  verifying: "active",
  merged: "finished",
  completed_with_pr: "finished",
  incomplete: "finished",
  failed: "finished",
  cancelled: "finished",
};

const PILLS: Record<RunState, Pill> = {
  needs_input: { label: "question", tone: "warn" },
  publishing: { label: "ready to publish", tone: "info" },
  paused: { label: "paused", tone: "warn" },
  draft: { label: "draft", tone: "idle" },
  preflight: { label: "checking inputs", tone: "info" },
  ready: { label: "ready", tone: "info" },
  queued: { label: "queued", tone: "info" },
  running: { label: "running", tone: "info" },
  verifying: { label: "verifying", tone: "info" },
  merged: { label: "merged", tone: "good" },
  completed_with_pr: { label: "pull request", tone: "good" },
  incomplete: { label: "incomplete", tone: "warn" },
  failed: { label: "failed", tone: "bad" },
  cancelled: { label: "cancelled", tone: "idle" },
};

export function groupOf(state: string): GroupId {
  return (GROUPS as Partial<Record<string, GroupId>>)[state] ?? "needs_you";
}

/** How long a run that failed or ended incomplete stays under "Needs you" after it ended. */
const RECENT_FAILURE_MS = 3 * 86_400_000;

const FAILURE_LINES: Partial<Record<string, string>> = {
  failed: "This run failed. Open it to see why.",
  incomplete: "This run ended incomplete. Open it to see why.",
};

/** The sentence for a run that lately failed or ended incomplete, else null. */
export function failureLine(
  run: Pick<RunRecord, "state" | "updated_at">,
  now: number,
): string | null {
  // A terminal state has no later move, so `updated_at` is when the run ended.
  const line = FAILURE_LINES[run.state];
  return line !== undefined && now - Date.parse(run.updated_at) <= RECENT_FAILURE_MS ? line : null;
}

export function pillFor(state: string): Pill {
  return (
    (PILLS as Partial<Record<string, Pill>>)[state] ?? {
      label: state.replaceAll("_", " "),
      tone: "idle",
    }
  );
}

export type Grouped = Record<GroupId, RunItem[]>;

/** Runs in each group, each group keeping the order the API gave (newest first). */
export function groupRuns(items: readonly RunItem[], now: number): Grouped {
  const grouped: Grouped = { needs_you: [], active: [], finished: [] };
  for (const item of items) {
    const group = failureLine(item.run, now) === null ? groupOf(item.run.state) : "needs_you";
    grouped[group].push(item);
  }
  return grouped;
}

export function mergeRuns(first: readonly RunItem[], rest: readonly RunItem[]): RunItem[] {
  const seen = new Set(first.map((item) => item.run.run_id));
  return [...first, ...rest.filter((item) => !seen.has(item.run.run_id))];
}
