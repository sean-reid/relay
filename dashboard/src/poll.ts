import { ApiError } from "./api/client.ts";
import type { Timers } from "./auth/session.ts";

export const POLL_INTERVAL_MS = 15_000;
export const POLL_BACKOFF_CAP_MS = 5 * 60_000;

export interface Visibility {
  hidden(): boolean;
  subscribe(listener: () => void): () => void;
}

export interface PollerDeps {
  tick: () => Promise<void>;
  visibility: Visibility;
  timers: Timers;
  now: () => number;
  intervalMs?: number;
}

export function nextDelayMs(
  intervalMs: number,
  failures: number,
  retryAfterMs: number | null,
): number {
  if (failures === 0) return intervalMs;
  const backoff = Math.min(POLL_BACKOFF_CAP_MS, intervalMs * 2 ** failures);
  return Math.min(POLL_BACKOFF_CAP_MS, Math.max(backoff, retryAfterMs ?? 0));
}

/** Runs `tick` now and then on a bounded schedule, only while the page is visible. */
export class Poller {
  private readonly deps: PollerDeps;
  private readonly interval: number;
  private timer: unknown = null;
  private failures = 0;
  private lastRun = Number.NEGATIVE_INFINITY;
  private running = false;
  private stopped = true;
  private unsubscribe: (() => void) | null = null;
  private retryAfterMs: number | null = null;

  constructor(deps: PollerDeps) {
    this.deps = deps;
    this.interval = deps.intervalMs ?? POLL_INTERVAL_MS;
  }

  start(): void {
    if (!this.stopped) return;
    this.stopped = false;
    this.unsubscribe = this.deps.visibility.subscribe(() => {
      if (this.deps.visibility.hidden()) this.cancel();
      else this.resume();
    });
    if (!this.deps.visibility.hidden()) void this.run();
  }

  stop(): void {
    this.stopped = true;
    this.cancel();
    this.unsubscribe?.();
    this.unsubscribe = null;
  }

  /** Fetch now, outside the schedule, for example after the owner asks to retry. */
  refreshNow(): void {
    if (this.stopped) return;
    this.cancel();
    void this.run();
  }

  private cancel(): void {
    if (this.timer !== null) this.deps.timers.clearTimeout(this.timer);
    this.timer = null;
  }

  private resume(): void {
    if (this.stopped || this.running) return;
    this.cancel();
    const wait = nextDelayMs(this.interval, this.failures, this.retryAfterMs);
    const due = this.lastRun + wait - this.deps.now();
    if (due <= 0) void this.run();
    else this.arm(due);
  }

  private arm(ms: number): void {
    this.timer = this.deps.timers.setTimeout(() => {
      this.timer = null;
      void this.run();
    }, ms);
  }

  private async run(): Promise<void> {
    if (this.running) return;
    this.running = true;
    this.lastRun = this.deps.now();
    try {
      await this.deps.tick();
      this.failures = 0;
      this.retryAfterMs = null;
    } catch (error) {
      this.failures += 1;
      this.retryAfterMs = error instanceof ApiError ? error.retryAfterMs : null;
      console.debug("poll failed", this.failures, error);
    } finally {
      this.running = false;
    }
    if (this.stopped || this.deps.visibility.hidden()) return;
    this.arm(nextDelayMs(this.interval, this.failures, this.retryAfterMs));
  }
}
