import type { RunItem, WorkerStatus } from "../api/types.ts";
import { shortId } from "../format.ts";

export interface SlotRow {
  runId: string;
  /** The run's project and short id, or the short id alone when the run is not loaded, then the
   * task id when there is one. */
  title: string;
  /** "carry running 12 min", or the run's reason for waiting. */
  text: string;
  /** A step past its limit, or a run waiting for a slot. */
  tone: "quiet" | "warn";
  waiting: boolean;
}

const STEPS: Record<string, string> = {
  control: "pause or cancel",
  carry: "attempt",
  request: "publish request",
  publish: "publishing",
};

/** "45 s", "12 min", "3 h 5 min". */
export function span(ms: number): string {
  const seconds = Math.max(0, Math.floor(ms / 1000));
  if (seconds < 60) return `${seconds} s`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes} min`;
  const hours = Math.floor(minutes / 60);
  const rest = minutes % 60;
  return rest === 0 ? `${hours} h` : `${hours} h ${rest} min`;
}

function titled(runId: string, taskId: string | undefined, runs: RunItem[] | null): string {
  const found = (runs ?? []).find((item) => item.run.run_id === runId);
  const run =
    found === undefined ? shortId(runId) : `${found.run.project_id} \u00b7 ${shortId(runId)}`;
  return taskId === undefined ? run : `${run} \u00b7 ${taskId}`;
}

/** The steps running in slots in the order the worker lists them, oldest first, then the runs
 * waiting for one, longest first; none unless the worker is working. */
export function slotRows(
  status: WorkerStatus | null,
  runs: RunItem[] | null,
  now: number,
): SlotRow[] {
  if (status === null || status.state !== "working") return [];
  const rows: SlotRow[] = [];
  for (const slot of status.slots ?? []) {
    const began = Date.parse(slot.started_at);
    const ran = Number.isNaN(began) ? 0 : Math.max(0, now - began);
    const limit = slot.limit_seconds * 1000;
    const over = ran > limit;
    const name = STEPS[slot.step] ?? slot.step;
    rows.push({
      runId: slot.run_id,
      title: titled(slot.run_id, slot.task_id, runs),
      text: over
        ? `${name} running ${span(ran)}, past its ${span(limit)} limit`
        : `${name} running ${span(ran)} of ${span(limit)}`,
      tone: over ? "warn" : "quiet",
      waiting: false,
    });
  }
  for (const wait of status.waiting ?? []) {
    rows.push({
      runId: wait.run_id,
      title: titled(wait.run_id, wait.task_id, runs),
      text: wait.reason,
      tone: "quiet",
      waiting: true,
    });
  }
  return rows;
}
