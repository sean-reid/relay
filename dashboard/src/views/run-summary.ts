import type { RunDetail, RunEvent, RunRecord } from "../api/types.ts";
import { h } from "../dom.ts";
import { shortId } from "../format.ts";
import type { PublishView } from "../publish/state.ts";
import { UNTRIED_LINE } from "../runs/carry.ts";
import { poolText } from "../runs/escalation.ts";
import { sourceText } from "../runs/estimate.ts";
import {
  breaksLine,
  passedLine,
  restLine,
  spentLine,
  stateLine,
  workingLine,
} from "../runs/plain.ts";
import { breakerSection } from "./run-breaker.ts";
import { candidateCard, history } from "./run-parts.ts";
import type { Fold } from "./fold.ts";

/** The sentences at the top of the page: state, spend, now, passed, waiting or failed. */
export function summaryLines(detail: RunDetail, view: PublishView, held: boolean): HTMLElement[] {
  const breaks = breaksLine(detail);
  const lines: [string, string][] = [
    ["say-state", stateLine(detail, view, held)],
    ["say-spent", spentLine(detail)],
    ["say-now", workingLine(detail)],
    ["say-passed", passedLine(detail)],
    ["say-rest", restLine(detail)],
    ...(breaks === null ? [] : ([["say-breaks", breaks]] as [string, string][])),
  ];
  return lines.map(([key, text]) => h("p", { class: "say", "data-key": key }, text));
}

export function runSub(run: RunRecord): string {
  return `${run.repository} → ${run.target_branch}`;
}

/** The run's own Details: ids, what was set aside, the combined change, and the history. */
export function runInternals(
  detail: RunDetail,
  events: readonly RunEvent[],
  now: number,
  fold: Fold,
): HTMLElement {
  const { run, escalation: pool, estimate, candidate } = detail;
  const source = estimate === null ? null : sourceText(estimate);
  return h(
    "div",
    { class: "card" },
    fold(
      "run",
      null,
      h(
        "p",
        { class: "m mono wrap", "data-key": "run-source" },
        `Run ${shortId(run.run_id)} · source ${shortId(run.source_commit)}`,
      ),
      pool !== null && h("p", { class: "m", "data-key": "pool" }, poolText(pool)),
      source !== null && h("p", { class: "m", "data-key": "estimate-source" }, source),
      detail.carry?.merge_untried === true &&
        h("p", { class: "m", "data-key": "untried" }, UNTRIED_LINE),
      candidate !== null && h("h2", { class: "sec" }, "Combined change"),
      candidate !== null && candidateCard(candidate),
      ...breakerSection(detail),
      h("h2", { class: "sec" }, "History"),
      events.length > 0 ? history(events, now) : h("p", { class: "muted pad" }, "No events yet."),
    ),
  );
}
