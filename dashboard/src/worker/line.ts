import type { RunItem, WorkerStatus } from "../api/types.ts";
import { formatClock } from "../format.ts";

export interface WorkerLine {
  text: string;
  tone: "quiet" | "warn";
}

const STEPS: Record<string, string> = {
  control: "applying a pause or cancel",
  carry: "working on a run",
  request: "reading a publish request",
  publish: "publishing a run",
};

const ALERTS: Record<string, string> = {
  no_heartbeat: "The worker stopped reporting and an alert was raised",
  start_failed: "The last attempt to start the worker failed",
  update_failed: "The last update of the worker's machine failed",
  dropped_notices: "The worker gave up sending some notices to your phone",
};

/** A run that came to the store after the worker went to sleep, so the starter will find it. */
function waitsForStart(runs: RunItem[] | null, since: string | null): boolean {
  const slept = since === null ? Number.NaN : Date.parse(since);
  return (runs ?? []).some(({ run }) => {
    if (run.state !== "queued" && run.state !== "running") return false;
    return Number.isNaN(slept) || Date.parse(run.updated_at) > slept;
  });
}

function asleep(status: WorkerStatus, runs: RunItem[] | null, now: number): string {
  if (status.reason === "month") return "Worker is asleep until the month turns";
  if (status.reason === "owner") return "Worker is asleep until you act";
  if (status.reason === "damaged") {
    return "Worker is asleep: a damaged run is parked. It starts again if you cancel that run, it changes, or after a day";
  }
  if (waitsForStart(runs, status.since)) {
    return "Worker is asleep. It starts within about five minutes.";
  }
  if (status.wake_at !== null) return `Worker is asleep until ${formatClock(status.wake_at, now)}`;
  return "Worker is asleep: nothing to do";
}

/** The one line the Runs page shows about the worker, or null when it has nothing to say. */
export function workerLine(
  status: WorkerStatus | null,
  runs: RunItem[] | null,
  now: number,
): WorkerLine | null {
  if (status === null || status.state === "none") return null;
  let text: string;
  let tone: WorkerLine["tone"] = "quiet";
  if (status.state === "working") {
    const step = status.step === null ? undefined : STEPS[status.step];
    text = step === undefined ? "Worker is running" : `Worker is running: ${step}`;
  } else if (status.state === "asleep") {
    text = asleep(status, runs, now);
  } else {
    tone = "warn";
    text =
      status.last_seen === null
        ? "Worker has not answered"
        : `Worker has not answered since ${formatClock(status.last_seen, now)}`;
  }
  const alert = status.alert;
  if (alert !== null) {
    const words = ALERTS[alert.kind] ?? "The worker raised an alert";
    return { text: `${text.replace(/\.$/, "")}. ${words} at ${formatClock(alert.at, now)}.`, tone };
  }
  return { text, tone };
}
