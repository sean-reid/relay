import { describe, expect, it } from "vitest";
import { parseConfig } from "./config.ts";

const good = {
  apiUrl: "https://api.example.com/",
  authUrl: "https://auth.example.com",
  clientId: "client-1",
  scopes: "openid email",
};

describe("parseConfig", () => {
  it("accepts https URLs and drops trailing slashes", () => {
    expect(parseConfig(good)).toEqual({ ...good, apiUrl: "https://api.example.com" });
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
