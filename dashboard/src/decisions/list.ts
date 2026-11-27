import type { Decision } from "../api/types.ts";
import type { Tone } from "../runs/group.ts";

export type DecisionFilter = "all" | "rejected";

const TONES: Record<string, Tone> = {
  accepted: "good",
  rejected: "bad",
  crashed: "bad",
  timed_out: "warn",
  fenced: "warn",
  claimed: "info",
  running: "info",
  submitted: "info",
  cancelled: "idle",
};

export function decisionKey(item: Decision): string {
  return `${item.run_id}/${item.attempt_id}`;
}

export function toneFor(state: string): Tone {
  return (TONES as Partial<Record<string, Tone>>)[state] ?? "idle";
}

export function words(text: string): string {
  return text.replaceAll("_", " ");
}

function newer(a: Decision, b: Decision): number {
  const by = Date.parse(b.at) - Date.parse(a.at);
  if (by !== 0 && !Number.isNaN(by)) return by;
  return decisionKey(b).localeCompare(decisionKey(a));
}

/** The decisions of `fresh` over those already held, one per attempt, newest first. */
export function mergeDecisions(fresh: readonly Decision[], held: readonly Decision[]): Decision[] {
  const byKey = new Map<string, Decision>();
  for (const item of held) byKey.set(decisionKey(item), item);
  for (const item of fresh) byKey.set(decisionKey(item), item);
  return [...byKey.values()].sort(newer);
}

export function filterDecisions(items: readonly Decision[], filter: DecisionFilter): Decision[] {
  return filter === "all" ? [...items] : items.filter((item) => item.state === "rejected");
}

/** The model and effort the attempt ran with, or null when it left no evidence. */
export function choice(item: Decision): string | null {
  const parts = [item.model, item.effort].filter(
    (part): part is string => part !== null && part !== "",
  );
  return parts.length > 0 ? parts.join(" · ") : null;
}
