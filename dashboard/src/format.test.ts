import { describe, expect, it } from "vitest";
import { parseRetryAfter } from "./api/client.ts";
import {
  formatAttemptCost,
  formatClock,
  formatCount,
  formatDate,
  formatMoney,
  relativeTime,
  shortId,
} from "./format.ts";
import { matchRoute } from "./router.ts";

describe("formatMoney", () => {
  it("shows two places for every amount", () => {
    expect(formatMoney("1")).toBe("$1.00");
    expect(formatMoney("5.000000000")).toBe("$5.00");
    expect(formatMoney("0.3708")).toBe("$0.37");
    expect(formatMoney("6.0641")).toBe("$6.06");
    expect(formatMoney("30.0000")).toBe("$30.00");
    expect(formatMoney("0")).toBe("$0.00");
  });

  it("rounds half up from nanodollars without a float", () => {
    expect(formatMoney("1.005")).toBe("$1.01");
    expect(formatMoney("1.004999999")).toBe("$1.00");
    expect(formatMoney("999999999.999999999")).toBe("$1,000,000,000.00");
  });

  it("marks a non-zero amount that rounds to nothing", () => {
    expect(formatMoney("0.004999999")).toBe("<$0.01");
    expect(formatMoney("0.005")).toBe("$0.01");
  });

  it("groups thousands and returns what it cannot parse unchanged", () => {
    expect(formatMoney("12345.6")).toBe("$12,345.60");
    expect(formatMoney("n/a")).toBe("n/a");
  });
});

describe("formatAttemptCost", () => {
  it("shows four places for every amount", () => {
    expect(formatAttemptCost("0.50")).toBe("$0.5000");
    expect(formatAttemptCost("0.079200000")).toBe("$0.0792");
    expect(formatAttemptCost("0")).toBe("$0.0000");
    expect(formatAttemptCost("0.00005")).toBe("$0.0001");
    expect(formatAttemptCost("0.000049999")).toBe("<$0.0001");
  });
});

describe("formatCount", () => {
  it("groups thousands", () => {
    expect(formatCount(40792)).toBe("40,792");
  });
});

describe("relativeTime", () => {
  const now = Date.parse("2026-11-26T12:00:00Z");
  it("describes the past", () => {
    expect(relativeTime("2026-11-26T11:59:48Z", now)).toBe("12 s ago");
    expect(relativeTime("2026-11-26T11:46:00Z", now)).toBe("14 min ago");
    expect(relativeTime("2026-11-26T06:00:00Z", now)).toBe("6 h ago");
    expect(relativeTime("2026-11-23T12:00:00Z", now)).toBe("3 d ago");
  });

  it("describes the future", () => {
    expect(relativeTime("2026-11-26T16:59:30Z", now)).toBe("in 5 h");
  });

  it("says just now inside five seconds either way", () => {
    expect(relativeTime("2026-11-26T11:59:57Z", now)).toBe("just now");
    expect(relativeTime("2026-11-26T12:00:03Z", now)).toBe("just now");
  });

  it("falls back to a date after thirty days", () => {
    expect(relativeTime("2026-09-01T12:00:00Z", now)).toMatch(/^1 Sep(t)? 2026$/);
  });

  it("returns an unparseable value unchanged", () => {
    expect(relativeTime("soon", now)).toBe("soon");
  });
});

process.env["TZ"] = "UTC";

describe("formatClock and formatDate", () => {
  const now = Date.parse("2026-11-26T12:00:00Z");
  it("shows only the time for today in the given zone", () => {
    expect(formatClock("2026-11-26T05:49:00Z", now)).toBe("05:49");
  });

  it("adds the day for another date", () => {
    expect(formatClock("2026-11-25T05:49:00Z", now)).toBe("25 Nov 05:49");
  });

  it("formats a date", () => {
    expect(formatDate("2026-11-26T05:49:00Z")).toBe("26 Nov 2026");
  });
});

describe("shortId", () => {
  it("keeps eight characters", () => {
    expect(shortId("c6bbaccc1234")).toBe("c6bbaccc");
  });
});

describe("parseRetryAfter", () => {
  const now = Date.parse("2026-11-26T12:00:00Z");
  it("reads seconds", () => {
    expect(parseRetryAfter("30", now)).toBe(30_000);
  });
  it("reads an HTTP date", () => {
    expect(parseRetryAfter("Thu, 26 Nov 2026 12:01:00 GMT", now)).toBe(60_000);
  });
  it("treats a date in the past as zero", () => {
    expect(parseRetryAfter("Thu, 26 Nov 2026 11:00:00 GMT", now)).toBe(0);
  });
  it("ignores nothing and nonsense", () => {
    expect(parseRetryAfter(null, now)).toBeNull();
    expect(parseRetryAfter("soon", now)).toBeNull();
  });
});

describe("matchRoute", () => {
  it("matches each path", () => {
    expect(matchRoute("/")).toEqual({ name: "runs" });
    expect(matchRoute("/runs/abc12345")).toEqual({ name: "run", id: "abc12345" });
    expect(matchRoute("/runs/abc12345/")).toEqual({ name: "run", id: "abc12345" });
    expect(matchRoute("/questions")).toEqual({ name: "questions" });
    expect(matchRoute("/budget")).toEqual({ name: "budget" });
  });

  it("does not match anything else", () => {
    expect(matchRoute("/runs")).toEqual({ name: "notfound" });
    expect(matchRoute("/runs/a/b")).toEqual({ name: "notfound" });
    expect(matchRoute("/runs/%E0%A4%A")).toEqual({ name: "notfound" });
    expect(matchRoute("/nope")).toEqual({ name: "notfound" });
    expect(matchRoute("/decisions")).toEqual({ name: "notfound" });
  });
});
