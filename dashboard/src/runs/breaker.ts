import type { BreakerFinding, BreakerProbe, RunBreaker } from "../api/types.ts";
import { formatMoney } from "../format.ts";

export const DAMAGED_LINE = "This run's breaker findings could not be read, so they are not shown.";
export const ADVICE_LINE = "The findings are advice. They never block a publish.";
export const COMMAND_HELD = "Command not shown.";
export const DETAIL_HELD = "Explanation not shown.";

const FINDINGS: Record<BreakerFinding, string> = {
  broke: "Breaks the result",
  special_cased: "Special-cased to the checks",
  weakened_assertion: "Weakened assertion",
  stub_passes: "A stub passes a check",
  nothing_found: "Found nothing",
};

export function findingWords(finding: BreakerFinding): string {
  return FINDINGS[finding];
}

/** A break that failed again when run a second time. */
export function confirmed(probe: BreakerProbe): boolean {
  return probe.finding === "broke" && probe.reproduced === true;
}

export function foundNothing(probe: BreakerProbe): boolean {
  return probe.finding === "nothing_found";
}

/** How a finding stands: confirmed, or the model's claim, with the second run when a break had one. */
export function standing(probe: BreakerProbe): { label: string; note: string | null } {
  if (confirmed(probe))
    return { label: "confirmed", note: "It failed again when run a second time." };
  const note =
    probe.finding === "broke" && probe.reproduced === false
      ? "It did not fail when run a second time."
      : null;
  return { label: "claimed, not confirmed", note };
}

const noun = (count: number, word: string): string => `${count} ${word}${count === 1 ? "" : "s"}`;

/** "A model tried to break the combined result with 3 probes. It finished. It cost up to $0.31." */
export function openingText(record: RunBreaker): string {
  const tried =
    record.probes.length === 0
      ? "A model tried to break the combined result and reported no probes."
      : `A model tried to break the combined result with ${noun(record.probes.length, "probe")}.`;
  const ended = {
    finished: "It finished.",
    capped: "Its budget ran out before it finished.",
    unfinished: "It did not finish.",
  }[record.ended];
  const cost =
    record.spent_usd === null
      ? ""
      : ` It cost ${record.spent_up_to ? "up to " : ""}${formatMoney(record.spent_usd)}.`;
  return `${tried} ${ended}${cost}`;
}

/** "3 probes found nothing.", or null when none did. */
export function nothingText(record: RunBreaker): string | null {
  const count = record.probes.filter(foundNothing).length;
  if (count === 0) return null;
  return `${noun(count, "probe")} found nothing.`;
}
