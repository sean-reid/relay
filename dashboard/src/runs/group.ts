import type { RunItem, RunState } from "../api/types.ts";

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
export function groupRuns(items: readonly RunItem[]): Grouped {
  const grouped: Grouped = { needs_you: [], active: [], finished: [] };
  for (const item of items) grouped[groupOf(item.run.state)].push(item);
  return grouped;
}

export function mergeRuns(first: readonly RunItem[], rest: readonly RunItem[]): RunItem[] {
  const seen = new Set(first.map((item) => item.run.run_id));
  return [...first, ...rest.filter((item) => !seen.has(item.run.run_id))];
}
