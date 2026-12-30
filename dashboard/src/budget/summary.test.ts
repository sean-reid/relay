import { describe, expect, it } from "vitest";
import type { Budget } from "../api/types.ts";
import {
  costPerAccepted,
  currentMonth,
  daysLeft,
  formatPercent,
  fromNanos,
  limitUse,
  modelMeters,
  monthLabel,
  needsRaise,
  runLabel,
  shiftMonth,
  spent,
  toNanos,
} from "./summary.ts";

function budget(over: Partial<Budget> = {}): Budget {
  return {
    month: "2026-11",
    limit_usd: "5.00",
    settled_usd: "0.0976",
    held_usd: "0.50",
    attempts: 3,
    accepted: 2,
    by_model: [
      { model: "sonnet", settled_usd: "0.0876", held_usd: "0.50", attempts: 2 },
      { model: "haiku", settled_usd: "0.01", held_usd: "0.00", attempts: 1 },
    ],
    by_run: [],
    unusable: 0,
    ...over,
  };
}

describe("nanodollar arithmetic", () => {
  it("round-trips decimal strings without a float", () => {
    expect(toNanos("0.000000001")).toBe(1n);
    expect(toNanos("12.5")).toBe(12_500_000_000n);
    expect(fromNanos(toNanos("0.0792"))).toBe("0.0792");
    expect(fromNanos(5_000_000_000n)).toBe("5.00");
    expect(fromNanos(999_999_999_999_999_999n)).toBe("999999999.999999999");
  });

  it("adds settled and held into what the month spent", () => {
    expect(fromNanos(spent(budget()))).toBe("0.5976");
    expect(fromNanos(spent({ settled_usd: "0.1", held_usd: "0.2", attempts: 1 }))).toBe("0.30");
  });
});

describe("costPerAccepted", () => {
  it("divides settled spend by accepted attempts, rounded to a hundredth of a cent", () => {
    expect(costPerAccepted(budget({ settled_usd: "0.0976", accepted: 2 }))).toBe("0.0488");
    expect(costPerAccepted(budget({ settled_usd: "1.00", accepted: 3 }))).toBe("0.3333");
    expect(costPerAccepted(budget({ settled_usd: "2.00", accepted: 3 }))).toBe("0.6667");
  });

  it("is null with nothing accepted", () => {
    expect(costPerAccepted(budget({ accepted: 0 }))).toBeNull();
  });
});

describe("limitUse", () => {
  it("is null with no limit", () => {
    expect(limitUse(budget({ limit_usd: null }))).toBeNull();
  });

  it("reports the share used and what is left", () => {
    const use = limitUse(budget({ settled_usd: "0.12", held_usd: "0.00" }));
    expect(use).toEqual({ fill: 2.4, percent: "2.4%", remaining: "4.88", over: false });
  });

  it("reports an overrun and caps the meter at full", () => {
    const use = limitUse(budget({ settled_usd: "6.00", held_usd: "0.50" }));
    expect(use).toEqual({ fill: 100, percent: "130%", remaining: "1.50", over: true });
  });

  it("shows the true percentage over the limit while the bar stays full", () => {
    const use = limitUse(budget({ settled_usd: "7.25", held_usd: "0.00" }));
    expect(use?.percent).toBe("145%");
    expect(use?.fill).toBe(100);
  });

  it("copes with a limit of zero", () => {
    expect(limitUse(budget({ limit_usd: "0.00", settled_usd: "0.00", held_usd: "0.00" }))).toEqual({
      fill: 0,
      percent: "0%",
      remaining: "0.00",
      over: false,
    });
    expect(limitUse(budget({ limit_usd: "0.00" }))?.percent).toBe("over");
  });
});

describe("modelMeters", () => {
  it("gives each model its share of the month, with a text figure", () => {
    const meters = modelMeters(budget());
    expect(meters.map((item) => [item.label, item.amount, item.percent])).toEqual([
      ["sonnet", "0.5876", "98.3%"],
      ["haiku", "0.01", "1.6%"],
    ]);
    expect(meters[0]?.fill).toBeCloseTo(98.3);
  });

  it("is empty with no models", () => {
    expect(modelMeters(budget({ by_model: [] }))).toEqual([]);
  });
});

describe("formatPercent", () => {
  it("never shows a share of something as zero", () => {
    expect(formatPercent(1n, 1_000_000n)).toBe("<0.1%");
    expect(formatPercent(0n, 5n)).toBe("0%");
    expect(formatPercent(5n, 0n)).toBe("0%");
    expect(formatPercent(1n, 2n)).toBe("50%");
  });
});

describe("months", () => {
  it("steps across a year boundary", () => {
    expect(shiftMonth("2026-01", -1)).toBe("2025-12");
    expect(shiftMonth("2025-12", 1)).toBe("2026-01");
    expect(shiftMonth("2026-11", -3)).toBe("2026-08");
  });

  it("names a month and takes the current one from the clock in UTC", () => {
    expect(monthLabel("2026-11")).toBe("November 2026");
    expect(currentMonth(Date.parse("2026-11-30T23:59:59Z"))).toBe("2026-11");
    expect(currentMonth(Date.parse("2026-12-01T00:00:00Z"))).toBe("2026-12");
  });

  it("counts whole days until the month turns", () => {
    expect(daysLeft(Date.parse("2026-11-27T12:00:00Z"))).toBe(4);
    expect(daysLeft(Date.parse("2026-11-30T23:00:00Z"))).toBe(1);
  });
});

describe("runLabel", () => {
  it("names the project and the short run id, or says the run is unknown", () => {
    const item = {
      run_id: "c6bbaccc-1111",
      project_id: "demo",
      settled_usd: "0",
      held_usd: "0",
      attempts: 1,
    };
    expect(runLabel(item)).toBe("demo · c6bbaccc");
    expect(runLabel({ ...item, project_id: null })).toBe("unknown run · c6bbaccc");
  });
});

describe("needsRaise", () => {
  const now = Date.parse("2026-11-20T12:00:00Z");
  const held = (since: string, id = "month-limit") => ({
    paused: true,
    changed_by: { kind: "controller", id },
    changed_at: since,
    spans: [],
    version: 1,
  });

  it("is so when the month is held, with room left on paper", () => {
    expect(needsRaise(budget(), held("2026-11-19T00:00:00Z"), now)).toBe(true);
    expect(needsRaise(budget({ limit_usd: null }), held("2026-11-19T00:00:00Z"), now)).toBe(true);
  });

  it("is so when spend is at or over the limit", () => {
    expect(needsRaise(budget({ limit_usd: "0.5976" }), null, now)).toBe(true);
    expect(needsRaise(budget({ limit_usd: "0.50" }), null, now)).toBe(true);
    expect(needsRaise(budget({ limit_usd: "0.60" }), null, now)).toBe(false);
  });

  it("is not so for another month, an old hold, or a pause the month limit did not set", () => {
    expect(needsRaise(budget({ month: "2026-10", limit_usd: "0.10" }), null, now)).toBe(false);
    expect(needsRaise(budget(), held("2026-10-30T00:00:00Z"), now)).toBe(false);
    expect(needsRaise(budget(), held("2026-11-19T00:00:00Z", "owner"), now)).toBe(false);
  });
});
