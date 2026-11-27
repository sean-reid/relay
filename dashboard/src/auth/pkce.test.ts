import { createHash } from "node:crypto";
import { describe, expect, it } from "vitest";
import {
  beginAuthorization,
  challengeFor,
  randomToken,
  readCallback,
  type Pending,
} from "./pkce.ts";

const pending: Pending = { state: "s-1", verifier: "v", nonce: "n", returnTo: "/runs/abc" };

describe("pkce", () => {
  it("derives the S256 challenge as the unpadded url-safe SHA-256 of the verifier", async () => {
    const verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p0r_wW1gFWFOEjXk";
    expect(await challengeFor(verifier)).toBe(
      createHash("sha256").update(verifier).digest("base64url"),
    );
  });

  it("makes url-safe random tokens that differ each time", () => {
    const a = randomToken();
    expect(a).toMatch(/^[A-Za-z0-9_-]{43}$/);
    expect(randomToken()).not.toBe(a);
  });

  it("builds an authorize url with the challenge, never the verifier", async () => {
    const { url, pending: made } = await beginAuthorization(
      "https://auth.example",
      "client-1",
      "openid email",
      "https://dash.example/",
      "/budget",
    );
    const query = new URL(url).searchParams;
    expect(url.startsWith("https://auth.example/oauth2/authorize?")).toBe(true);
    expect(query.get("response_type")).toBe("code");
    expect(query.get("client_id")).toBe("client-1");
    expect(query.get("redirect_uri")).toBe("https://dash.example/");
    expect(query.get("scope")).toBe("openid email");
    expect(query.get("code_challenge_method")).toBe("S256");
    expect(query.get("code_challenge")).toBe(await challengeFor(made.verifier));
    expect(query.get("state")).toBe(made.state);
    expect(query.get("nonce")).toBe(made.nonce);
    expect(url).not.toContain(made.verifier);
    expect(made.verifier.length).toBeGreaterThanOrEqual(43);
    expect(made.returnTo).toBe("/budget");
  });
});

describe("readCallback", () => {
  it("ignores a plain page load", () => {
    expect(readCallback("", pending)).toEqual({ kind: "none" });
    expect(readCallback("?foo=1", null)).toEqual({ kind: "none" });
  });

  it("returns the code when the state matches", () => {
    expect(readCallback("?code=abc&state=s-1", pending)).toEqual({ kind: "code", code: "abc" });
  });

  it("refuses a state that differs", () => {
    expect(readCallback("?code=abc&state=other", pending).kind).toBe("error");
  });

  it("refuses a callback this browser never started", () => {
    expect(readCallback("?code=abc&state=s-1", null).kind).toBe("error");
  });

  it("reports an error from the provider once the state matches", () => {
    expect(readCallback("?error=access_denied&error_description=no&state=s-1", pending)).toEqual({
      kind: "error",
      message: "no",
    });
  });
});
