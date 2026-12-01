import { describe, expect, it } from "vitest";
import { POLL_INTERVAL_MAX_MS, POLL_INTERVAL_MIN_MS, parseConfig } from "./config.ts";
import { POLL_INTERVAL_MS } from "./poll.ts";

const good = {
  apiUrl: "https://api.example.com/",
  authUrl: "https://auth.example.com",
  clientId: "client-1",
  scopes: "openid email",
};

describe("parseConfig", () => {
  it("accepts https URLs and drops trailing slashes", () => {
    expect(parseConfig(good)).toEqual({
      ...good,
      apiUrl: "https://api.example.com",
      pollIntervalMs: POLL_INTERVAL_MS,
    });
  });

  it("polls every 15 seconds when the config does not say", () => {
    expect(parseConfig(good).pollIntervalMs).toBe(15_000);
  });

  it("takes a poll interval inside the bounds", () => {
    for (const pollIntervalMs of [POLL_INTERVAL_MIN_MS, 500, POLL_INTERVAL_MAX_MS]) {
      expect(parseConfig({ ...good, pollIntervalMs }).pollIntervalMs).toBe(pollIntervalMs);
    }
  });

  it("refuses a poll interval that is out of bounds, fractional, or not a number", () => {
    const bad = [
      POLL_INTERVAL_MIN_MS - 1,
      0,
      -1,
      POLL_INTERVAL_MAX_MS + 1,
      500.5,
      "500",
      null,
      NaN,
    ];
    for (const pollIntervalMs of bad) {
      expect(() => parseConfig({ ...good, pollIntervalMs })).toThrow(/pollIntervalMs/);
    }
  });

  it("accepts http only for localhost and loopback", () => {
    for (const host of ["localhost:4000", "127.0.0.1:4000", "[::1]:4000"]) {
      expect(parseConfig({ ...good, apiUrl: `http://${host}` }).apiUrl).toBe(`http://${host}`);
    }
  });

  it("refuses http to any other host", () => {
    expect(() => parseConfig({ ...good, authUrl: "http://auth.example.com" })).toThrow(/https/);
    expect(() => parseConfig({ ...good, apiUrl: "http://localhost.evil.example" })).toThrow(
      /https/,
    );
  });

  it("refuses other schemes and things that are not URLs", () => {
    expect(() => parseConfig({ ...good, apiUrl: "javascript:alert(1)" })).toThrow();
    expect(() => parseConfig({ ...good, apiUrl: "api.example.com" })).toThrow(/not a URL/);
  });

  it("names a missing key", () => {
    expect(() => parseConfig({ ...good, clientId: "" })).toThrow(/clientId/);
    expect(() => parseConfig(null)).toThrow();
  });
});
