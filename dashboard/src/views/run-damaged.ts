import { isDamaged, type DamagedRun, type RunAnswer } from "../api/types.ts";
import { controlView } from "../control/state.ts";
import { h, type Child } from "../dom.ts";
import { formatMoney, shortId } from "../format.ts";
import { pillFor } from "../runs/group.ts";
import { pill } from "./chrome.ts";
import type { Offer } from "./control-panel.ts";

export const UNREADABLE_LINES: Record<DamagedRun["unreadable"]["part"], string> = {
  record: "Relay can't read the saved state of this run.",
  manifest: "Relay can't read the handoff saved for this run.",
  records: "Relay can't read some of what is saved for this run.",
};

const REPAIR = "Update relay if a newer version wrote it, or repair what is stored.";

export function readable(answer: RunAnswer | null): answer is Exclude<RunAnswer, DamagedRun> {
  return answer !== null && !isDamaged(answer);
}

/** What the controls act on, or null when no stored state is known. */
export function damagedTarget({ unreadable, control, control_damaged }: DamagedRun) {
  const { state } = unreadable;
  return state === null ? null : { run: { state }, control, control_damaged };
}

export function offerFor(found: DamagedRun): Offer {
  return found.unreadable.cancel ? "cancel" : "none";
}

/** The sentence for a run that has not ended and cannot be cancelled. A held request that cannot
 * be read has its own line from the controls. */
function withoutCancel(found: DamagedRun): string | null {
  const target = damagedTarget(found);
  if (found.unreadable.cancel) return null;
  if (target === null) return `Relay can't cancel a run without reading its saved state. ${REPAIR}`;
  const view = controlView(target).kind;
  if (view === "none" || view === "damaged" || view === "cancel-asked") return null;
  return `Relay can't cancel it, because cancelling needs what is saved about this run's tasks and attempts, and that can't be read. ${REPAIR}`;
}

/** The top card of a damaged run's page: what is wrong, what is known, and what can be done. */
export function damagedCardState(found: DamagedRun, controls: Child[]): HTMLElement {
  const { run, unreadable } = found;
  const { state } = unreadable;
  const advice = withoutCancel(found);
  const fact = (key: string, text: string): HTMLElement =>
    h("p", { class: "m", "data-key": key }, text);
  return h(
    "section",
    { class: "card", "aria-label": "State", tabindex: "-1", "data-key": "state" },
    h("div", { class: "row" }, pill("damaged", "bad")),
    h("p", { class: "blocker", "data-key": "unreadable" }, UNREADABLE_LINES[unreadable.part]),
    advice !== null && fact("advice", advice),
    h("p", { class: "m mono wrap", "data-key": "run-id" }, `Run ${run.run_id}`),
    state !== null && fact("stored-state", `Stored state: ${pillFor(state).label}`),
    run.budget_total_usd !== undefined &&
      fact("budget", `${formatMoney(run.budget_total_usd)} run budget`),
    ...controls,
  );
}

export function damagedHeading(run: DamagedRun["run"]): { title: string; sub: string } {
  const { run_id, project_id, repository, source_commit, target_branch } = run;
  return {
    title: project_id ?? `Run ${shortId(run_id)}`,
    sub:
      repository === undefined || source_commit === undefined || target_branch === undefined
        ? ""
        : `${shortId(run_id)} · ${repository}@${shortId(source_commit)} → ${target_branch}`,
  };
}
