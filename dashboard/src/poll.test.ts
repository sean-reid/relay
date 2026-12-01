import { describe, expect, it } from "vitest";
import { ApiError } from "./api/client.ts";
import { POLL_BACKOFF_CAP_MS, POLL_INTERVAL_MS, Poller, nextDelayMs } from "./poll.ts";

class Clock {
  now = 0;
  private id = 1;
  private readonly timers = new Map<number, { at: number; fn: () => void }>();
  setTimeout = (fn: () => void, ms: number): unknown => {
    const id = this.id++;
    this.timers.set(id, { at: this.now + ms, fn });
    return id;
  };
  clearTimeout = (handle: unknown): void => {
    this.timers.delete(handle as number);
  };
  get armed(): number {
    return this.timers.size;
  }
  async advance(ms: number): Promise<void> {
    const end = this.now + ms;
    for (;;) {
      const due = [...this.timers.entries()]
        .filter(([, t]) => t.at <= end)
        .sort((a, b) => a[1].at - b[1].at)[0];
      if (due === undefined) break;
      this.timers.delete(due[0]);
      this.now = due[1].at;
      due[1].fn();
      await settle();
    }
    this.now = end;
  }
}

const settle = async (): Promise<void> => {
  for (let i = 0; i < 10; i += 1) await Promise.resolve();
};

function setup(results: (call: number) => Error | null, intervalMs?: number) {
  const clock = new Clock();
  let hidden = false;
  const listeners = new Set<() => void>();
  let calls = 0;
  const poller = new Poller({
    tick: () => {
      calls += 1;
      const failure = results(calls);
      return failure ? Promise.reject(failure) : Promise.resolve();
    },
    visibility: {
      hidden: () => hidden,
      subscribe(listener) {
        listeners.add(listener);
        return () => listeners.delete(listener);
      },
    },
    timers: clock,
    now: () => clock.now,
    ...(intervalMs === undefined ? {} : { intervalMs }),
  });
  return {
    clock,
    poller,
    calls: () => calls,
    setHidden(value: boolean) {
      hidden = value;
      for (const listener of [...listeners]) listener();
    },
  };
}

describe("nextDelayMs", () => {
  it("is the interval while healthy", () => {
    expect(nextDelayMs(15_000, 0, null)).toBe(15_000);
  });

  it("doubles per failure and caps", () => {
    expect(nextDelayMs(15_000, 1, null)).toBe(30_000);
    expect(nextDelayMs(15_000, 2, null)).toBe(60_000);
    expect(nextDelayMs(15_000, 10, null)).toBe(POLL_BACKOFF_CAP_MS);
  });

  it("backs off from a configured interval", () => {
    expect(nextDelayMs(500, 0, null)).toBe(500);
    expect(nextDelayMs(500, 1, null)).toBe(1_000);
    expect(nextDelayMs(500, 3, null)).toBe(4_000);
    expect(nextDelayMs(250, 20, null)).toBe(POLL_BACKOFF_CAP_MS);
  });

  it("waits at least as long as Retry-After asked", () => {
    expect(nextDelayMs(15_000, 1, 120_000)).toBe(120_000);
    expect(nextDelayMs(15_000, 1, 1_000)).toBe(30_000);
    expect(nextDelayMs(15_000, 1, 10 * 60_000)).toBe(POLL_BACKOFF_CAP_MS);
  });
});

describe("Poller", () => {
  it("fetches at a configured interval and backs off from it after a failure", async () => {
    const t = setup((call) => (call === 2 ? new Error("down") : null), 500);
    t.poller.start();
    await settle();
    await t.clock.advance(499);
    expect(t.calls()).toBe(1);
    await t.clock.advance(1);
    expect(t.calls()).toBe(2);
    await t.clock.advance(999);
    expect(t.calls()).toBe(2);
    await t.clock.advance(1);
    expect(t.calls()).toBe(3);
    await t.clock.advance(500);
    expect(t.calls()).toBe(4);
    t.poller.stop();
  });

  it("fetches at once and then every 15 seconds", async () => {
    const t = setup(() => null);
    t.poller.start();
    await settle();
    expect(t.calls()).toBe(1);
    await t.clock.advance(POLL_INTERVAL_MS - 1);
    expect(t.calls()).toBe(1);
    await t.clock.advance(1);
    expect(t.calls()).toBe(2);
    await t.clock.advance(POLL_INTERVAL_MS);
    expect(t.calls()).toBe(3);
    t.poller.stop();
    expect(t.clock.armed).toBe(0);
  });

  it("does not start while hidden and starts when shown", async () => {
    const t = setup(() => null);
    t.setHidden(true);
    t.poller.start();
    await t.clock.advance(60_000);
    expect(t.calls()).toBe(0);
    t.setHidden(false);
    await settle();
    expect(t.calls()).toBe(1);
  });

  it("stops polling when hidden and resumes immediately if the interval has passed", async () => {
    const t = setup(() => null);
    t.poller.start();
    await settle();
    await t.clock.advance(5_000);
    t.setHidden(true);
    expect(t.clock.armed).toBe(0);
    await t.clock.advance(10 * 60_000);
    expect(t.calls()).toBe(1);
    t.setHidden(false);
    await settle();
    expect(t.calls()).toBe(2);
  });

  it("waits out the remainder of the interval when shown early", async () => {
    const t = setup(() => null);
    t.poller.start();
    await settle();
    await t.clock.advance(4_000);
    t.setHidden(true);
    await t.clock.advance(3_000);
    t.setHidden(false);
    await settle();
    expect(t.calls()).toBe(1);
    await t.clock.advance(7_999);
    expect(t.calls()).toBe(1);
    await t.clock.advance(1);
    expect(t.calls()).toBe(2);
  });

  it("backs off after errors and returns to the interval after a success", async () => {
    const t = setup((call) => (call <= 2 ? new ApiError("network", 0, "down") : null));
    t.poller.start();
    await settle();
    expect(t.calls()).toBe(1);
    await t.clock.advance(29_999);
    expect(t.calls()).toBe(1);
    await t.clock.advance(1);
    expect(t.calls()).toBe(2);
    await t.clock.advance(59_999);
    expect(t.calls()).toBe(2);
    await t.clock.advance(1);
    expect(t.calls()).toBe(3);
    await t.clock.advance(POLL_INTERVAL_MS);
    expect(t.calls()).toBe(4);
  });

  it("honours Retry-After on the next attempt", async () => {
    const t = setup((call) =>
      call === 1 ? new ApiError("throttled", 429, "slow", null, 90_000) : null,
    );
    t.poller.start();
    await settle();
    await t.clock.advance(89_999);
    expect(t.calls()).toBe(1);
    await t.clock.advance(1);
    expect(t.calls()).toBe(2);
  });

  it("never overlaps a slow fetch with the next one", async () => {
    const clock = new Clock();
    let calls = 0;
    let release: () => void = () => undefined;
    const poller = new Poller({
      tick: () => {
        calls += 1;
        return new Promise<void>((resolve) => {
          release = resolve;
        });
      },
      visibility: { hidden: () => false, subscribe: () => () => undefined },
      timers: clock,
      now: () => clock.now,
    });
    poller.start();
    poller.refreshNow();
    await settle();
    expect(calls).toBe(1);
    release();
    await settle();
    poller.stop();
  });
});
