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

const DUE_WITHIN = 5 * 60_000;

/** A run that was queued or running before the worker went to sleep. */
function waitsAlready(runs: RunItem[] | null): boolean {
  return (runs ?? []).some(({ run }) => run.state === "queued" || run.state === "running");
}

function asleep(status: WorkerStatus, runs: RunItem[] | null, now: number): WorkerLine {
  if (status.reason === "month")
    return { text: "Worker is asleep until the month turns", tone: "quiet" };
  if (status.reason === "owner") return { text: "Worker is asleep until you act", tone: "quiet" };
  if (status.reason === "damaged") {
    return {
      text: "Worker is asleep: a damaged run is parked. It starts again if you cancel that run, it changes, or after a day",
      tone: "quiet",
    };
  }
  if (waitsForStart(runs, status.since)) {
    return { text: "Worker is asleep. It starts within about five minutes.", tone: "quiet" };
  }
  if (status.wake_at !== null) {
    const wake = Date.parse(status.wake_at);
    const clock = formatClock(status.wake_at, now);
    if (Number.isNaN(wake) || wake > now)
      return { text: `Worker is asleep until ${clock}`, tone: "quiet" };
    if (now - wake < DUE_WITHIN)
      return { text: `Worker is asleep. Its start is due at ${clock}`, tone: "quiet" };
    return { text: `Worker is asleep. Its start at ${clock} is overdue`, tone: "warn" };
  }
  if (waitsAlready(runs))
    return { text: "Worker is asleep. A waiting run has no start time", tone: "quiet" };
  return { text: "Worker is asleep: nothing to do", tone: "quiet" };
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
  if (status.state === "starting") {
    const asked =
      status.since === null ? "" : ` It was asked at ${formatClock(status.since, now)}.`;
    if (status.late === true) {
      tone = "warn";
      text = `Worker is late to start.${asked}`;
    } else {
      text = `Worker is starting.${asked}`;
    }
  } else if (status.state === "working") {
    const running = new Set(status.slots?.map((slot) => slot.run_id)).size;
    const step =
      running > 1
        ? `working on ${running} runs`
        : status.step === null
          ? undefined
          : STEPS[status.step];
    text = step === undefined ? "Worker is running" : `Worker is running: ${step}`;
  } else if (status.state === "asleep") {
    ({ text, tone } = asleep(status, runs, now));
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
