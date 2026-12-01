import { beforeEach, describe, expect, it } from "vitest";
import { challengeFor } from "./pkce.ts";
import {
  PENDING_KEY,
  REFRESH_KEY,
  Session,
  refreshDelayMs,
  refreshLeadMs,
  type KeyValue,
  type Timers,
} from "./session.ts";

const config = {
  apiUrl: "https://api.example",
  authUrl: "https://auth.example",
  issuer: "https://issuer.example",
  clientId: "client-1",
  scopes: "openid email",
  pollIntervalMs: 15_000,
};

class Store implements KeyValue {
  data = new Map<string, string>();
  getItem(key: string): string | null {
    return this.data.get(key) ?? null;
  }
  setItem(key: string, value: string): void {
    this.data.set(key, value);
  }
  removeItem(key: string): void {
    this.data.delete(key);
  }
}

class FakeTimers implements Timers {
  now = 0;
  private next = 1;
  private readonly pending = new Map<number, { at: number; fn: () => void }>();
  setTimeout(fn: () => void, ms: number): unknown {
    const id = this.next++;
    this.pending.set(id, { at: this.now + ms, fn });
    return id;
  }
  clearTimeout(handle: unknown): void {
    this.pending.delete(handle as number);
  }
  get delays(): number[] {
    return [...this.pending.values()].map((t) => t.at - this.now);
  }
  async advance(ms: number): Promise<void> {
    const end = this.now + ms;
    for (;;) {
      const due = [...this.pending.entries()]
        .filter(([, t]) => t.at <= end)
        .sort((a, b) => a[1].at - b[1].at)[0];
      if (due === undefined) break;
      this.pending.delete(due[0]);
      this.now = due[1].at;
      due[1].fn();
      await flush();
    }
    this.now = end;
  }
}

const flush = async (): Promise<void> => {
  for (let i = 0; i < 10; i += 1) await Promise.resolve();
};

function jwt(claims: Record<string, unknown>): string {
  const part = (value: unknown): string =>
    btoa(JSON.stringify(value)).replaceAll("+", "-").replaceAll("/", "_").replaceAll("=", "");
  return `${part({ alg: "none" })}.${part(claims)}.sig`;
}

interface Call {
  url: string;
  body: URLSearchParams;
}

function harness(answer: (call: Call) => Response | Promise<Response>) {
  const calls: Call[] = [];
  const timers = new FakeTimers();
  const persistent = new Store();
  const transient = new Store();
  const navigated: string[] = [];
  const fetcher: typeof fetch = async (input, init) => {
    const body = typeof init?.body === "string" ? init.body : "";
    const call = { url: input as string, body: new URLSearchParams(body) };
    calls.push(call);
    return answer(call);
  };
  const session = new Session({
    config,
    fetcher,
    persistent,
    transient,
    now: () => timers.now,
    timers,
    origin: "https://dash.example",
    navigate: (url) => navigated.push(url),
  });
  return { session, calls, timers, persistent, transient, navigated };
}

const json = (body: unknown, status = 200): Response =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

describe("refresh timing", () => {
  it("refreshes a minute before a normal token expires", () => {
    expect(refreshDelayMs(3_600_000)).toBe(3_540_000);
    expect(refreshLeadMs(3_600_000)).toBe(60_000);
  });

  it("uses a fifth of a short lifetime as the lead", () => {
    expect(refreshLeadMs(100_000)).toBe(20_000);
    expect(refreshDelayMs(100_000)).toBe(80_000);
  });
});

describe("sign-in callback", () => {
  let lastNonce = "";
  const respond = (call: Call): Response => {
    if (call.body.get("grant_type") === "authorization_code") {
      return json({
        access_token: "access-1",
        id_token: jwt({ email: "owner@example.com", nonce: lastNonce }),
        refresh_token: "refresh-1",
        expires_in: 3600,
      });
    }
    return json({ access_token: "access-2", expires_in: 3600 });
  };
  beforeEach(() => {
    lastNonce = "";
  });

  async function signedInAfterCallback(h: ReturnType<typeof harness>) {
    await h.session.signIn("/runs/abc12345");
    const url = new URL(h.navigated[0] ?? "");
    lastNonce = url.searchParams.get("nonce") ?? "";
    return { url, state: url.searchParams.get("state") ?? "" };
  }

  it("sends the verifier at the token endpoint and shows the id token email", async () => {
    const h = harness(respond);
    const { url, state } = await signedInAfterCallback(h);
    const restored: string[] = [];
    await h.session.start(`?code=the-code&state=${state}`, (path) => restored.push(path));

    const exchange = h.calls[0];
    expect(exchange?.url).toBe("https://auth.example/oauth2/token");
    expect(exchange?.body.get("code")).toBe("the-code");
    expect(exchange?.body.get("redirect_uri")).toBe("https://dash.example/");
    expect(exchange?.body.get("client_id")).toBe("client-1");
    const verifier = exchange?.body.get("code_verifier") ?? "";
    expect(await challengeFor(verifier)).toBe(url.searchParams.get("code_challenge"));
    expect(h.session.state).toEqual({ kind: "signedIn", email: "owner@example.com" });
    expect(restored).toEqual(["/runs/abc12345"]);
    expect(h.transient.getItem(PENDING_KEY)).toBeNull();
  });

  it("keeps the refresh token in persistent storage and the access token out of it", async () => {
    const h = harness(respond);
    const { state } = await signedInAfterCallback(h);
    await h.session.start(`?code=c&state=${state}`, () => undefined);
    expect(h.persistent.getItem(REFRESH_KEY)).toBe("refresh-1");
    const stored = JSON.stringify([...h.persistent.data, ...h.transient.data]);
    expect(stored).not.toContain("access-1");
    expect(await h.session.token()).toBe("access-1");
  });

  it("refuses a callback whose state differs and makes no token request", async () => {
    const h = harness(respond);
    await signedInAfterCallback(h);
    await h.session.start("?code=c&state=forged", () => undefined);
    expect(h.calls).toHaveLength(0);
    expect(h.session.state.kind).toBe("signedOut");
    expect(h.persistent.getItem(REFRESH_KEY)).toBeNull();
  });

  it("refuses an id token whose nonce differs", async () => {
    const h = harness(respond);
    const { state } = await signedInAfterCallback(h);
    lastNonce = "someone-else";
    await h.session.start(`?code=c&state=${state}`, () => undefined);
    expect(h.session.state).toMatchObject({ kind: "signedOut", reason: "error" });
    expect(h.persistent.getItem(REFRESH_KEY)).toBeNull();
  });

  it("refreshes before expiry and keeps the refresh token the response omits", async () => {
    const h = harness(respond);
    const { state } = await signedInAfterCallback(h);
    await h.session.start(`?code=c&state=${state}`, () => undefined);
    expect(h.timers.delays).toEqual([3_540_000]);
    await h.timers.advance(3_539_999);
    expect(h.calls).toHaveLength(1);
    await h.timers.advance(1);
    expect(h.calls).toHaveLength(2);
    expect(h.calls[1]?.body.get("grant_type")).toBe("refresh_token");
    expect(h.calls[1]?.body.get("refresh_token")).toBe("refresh-1");
    expect(h.persistent.getItem(REFRESH_KEY)).toBe("refresh-1");
    expect(await h.session.token()).toBe("access-2");
    expect(h.session.state).toMatchObject({ kind: "signedIn", email: "owner@example.com" });
  });
});

describe("boot with a stored refresh token", () => {
  it("shows signed out when there is nothing stored", async () => {
    const h = harness(() => json({}));
    await h.session.start("", () => undefined);
    expect(h.session.state).toMatchObject({ kind: "signedOut", reason: "none" });
    expect(h.calls).toHaveLength(0);
  });

  it("signs in from the refresh token", async () => {
    const h = harness(() =>
      json({
        access_token: "a",
        id_token: jwt({ email: "owner@example.com" }),
        expires_in: 3600,
      }),
    );
    h.persistent.setItem(REFRESH_KEY, "stored");
    await h.session.start("", () => undefined);
    expect(h.session.state).toMatchObject({ kind: "signedIn", email: "owner@example.com" });
  });

  it("clears a refresh token the service rejects", async () => {
    const h = harness(() => json({ error: "invalid_grant" }, 400));
    h.persistent.setItem(REFRESH_KEY, "stale");
    await h.session.start("", () => undefined);
    expect(h.session.state).toMatchObject({ kind: "signedOut", reason: "expired" });
    expect(h.persistent.getItem(REFRESH_KEY)).toBeNull();
  });

  it("keeps the token and retries with backoff when the service is unreachable", async () => {
    let up = false;
    const h = harness(() => {
      if (!up) throw new TypeError("offline");
      return json({ access_token: "a", id_token: jwt({ email: "o@x" }), expires_in: 3600 });
    });
    h.persistent.setItem(REFRESH_KEY, "kept");
    await h.session.start("", () => undefined);
    expect(h.session.state.kind).toBe("unreachable");
    expect(h.persistent.getItem(REFRESH_KEY)).toBe("kept");
    expect(h.timers.delays).toEqual([5_000]);
    await h.timers.advance(5_000);
    expect(h.timers.delays).toEqual([10_000]);
    up = true;
    await h.timers.advance(10_000);
    expect(h.session.state.kind).toBe("signedIn");
  });
});

describe("token()", () => {
  it("refreshes when the held token is inside the lead window", async () => {
    let n = 0;
    const h = harness(() => {
      n += 1;
      return json({
        access_token: `a${n}`,
        id_token: jwt({ email: "o@x" }),
        refresh_token: "r",
        expires_in: 3600,
      });
    });
    h.persistent.setItem(REFRESH_KEY, "r");
    await h.session.start("", () => undefined);
    expect(await h.session.token()).toBe("a1");
    h.timers.now += 3_541_000;
    expect(await h.session.token()).toBe("a2");
  });

  it("coalesces concurrent refreshes into one request", async () => {
    const h = harness(() =>
      json({ access_token: "a", id_token: jwt({ email: "o@x" }), expires_in: 3600 }),
    );
    h.persistent.setItem(REFRESH_KEY, "r");
    await h.session.start("", () => undefined);
    h.calls.length = 0;
    await Promise.all([h.session.refresh(), h.session.refresh(), h.session.refresh()]);
    expect(h.calls).toHaveLength(1);
  });
});

describe("signOut", () => {
  it("revokes the refresh token and clears every trace", async () => {
    const h = harness(() =>
      json({ access_token: "a", id_token: jwt({ email: "o@x" }), expires_in: 3600 }),
    );
    h.persistent.setItem(REFRESH_KEY, "to-revoke");
    await h.session.start("", () => undefined);
    h.calls.length = 0;
    await h.session.signOut();
    expect(h.calls).toHaveLength(1);
    expect(h.calls[0]?.url).toBe("https://auth.example/oauth2/revoke");
    expect(h.calls[0]?.body.get("token")).toBe("to-revoke");
    expect(h.calls[0]?.body.get("client_id")).toBe("client-1");
    expect(h.persistent.getItem(REFRESH_KEY)).toBeNull();
    expect(h.timers.delays).toEqual([]);
    expect(h.session.state).toMatchObject({ kind: "signedOut", reason: "loggedOut" });
    expect(await h.session.token()).toBeNull();
  });
});

const signedInBody = (): Response =>
  json({ access_token: "a", id_token: jwt({ email: "o@x" }), expires_in: 3600 });

describe("token endpoint errors", () => {
  const boot = async (status: number, body: unknown) => {
    const h = harness(() => json(body, status));
    h.persistent.setItem(REFRESH_KEY, "kept");
    await h.session.start("", () => undefined);
    return h;
  };

  it("treats 401 as a rejected token", async () => {
    const h = await boot(401, {});
    expect(h.session.state).toMatchObject({ kind: "signedOut", reason: "expired" });
    expect(h.persistent.getItem(REFRESH_KEY)).toBeNull();
  });

  it("treats 429 as transient: the token stays and a retry is scheduled", async () => {
    const h = await boot(429, { error: "too_many_requests" });
    expect(h.session.state.kind).toBe("unreachable");
    expect(h.persistent.getItem(REFRESH_KEY)).toBe("kept");
    expect(h.timers.delays).toEqual([5_000]);
  });

  it("treats 408, 400 without invalid_grant, and 403 as transient", async () => {
    for (const [status, body] of [
      [408, {}],
      [400, { error: "invalid_request" }],
      [403, { error: "forbidden" }],
    ] as const) {
      const h = await boot(status, body);
      expect(h.persistent.getItem(REFRESH_KEY), String(status)).toBe("kept");
      expect(h.session.state.kind, String(status)).toBe("unreachable");
    }
  });

  it("keeps a signed-in session through a 429 on a later refresh", async () => {
    let status = 200;
    const h = harness(() => (status === 200 ? signedInBody() : json({}, status)));
    h.persistent.setItem(REFRESH_KEY, "kept");
    await h.session.start("", () => undefined);
    status = 429;
    await h.session.refresh();
    expect(h.session.state.kind).toBe("signedIn");
    expect(h.persistent.getItem(REFRESH_KEY)).toBe("kept");
  });
});

describe("sign out while a refresh is pending", () => {
  async function pending() {
    const waiting: ((response: Response) => void)[] = [];
    let hold = false;
    const h = harness((call) => {
      if (call.url.endsWith("/oauth2/revoke")) return new Response("", { status: 200 });
      if (hold) return new Promise<Response>((resolve) => waiting.push(resolve));
      return signedInBody();
    });
    h.persistent.setItem(REFRESH_KEY, "r");
    await h.session.start("", () => undefined);
    hold = true;
    const refreshing = h.session.refresh();
    await flush();
    await h.session.signOut();
    return { h, waiting, refreshing };
  }

  it("ignores a refresh that succeeds after sign out", async () => {
    const { h, waiting, refreshing } = await pending();
    waiting[0]?.(
      json({
        access_token: "late",
        id_token: jwt({ email: "o@x" }),
        refresh_token: "late-r",
        expires_in: 3600,
      }),
    );
    await refreshing;
    expect(h.session.state).toMatchObject({ kind: "signedOut", reason: "loggedOut" });
    expect(h.persistent.getItem(REFRESH_KEY)).toBeNull();
    expect(h.timers.delays).toEqual([]);
    expect(await h.session.token()).toBeNull();
  });

  it("ignores a refresh that fails transiently after sign out", async () => {
    const { h, waiting, refreshing } = await pending();
    waiting[0]?.(json({}, 429));
    await refreshing;
    expect(h.session.state).toMatchObject({ kind: "signedOut", reason: "loggedOut" });
    expect(h.timers.delays).toEqual([]);
  });

  it("ignores a refresh the service rejects after sign out", async () => {
    const { h, waiting, refreshing } = await pending();
    waiting[0]?.(json({ error: "invalid_grant" }, 400));
    await refreshing;
    expect(h.session.state).toMatchObject({ kind: "signedOut", reason: "loggedOut" });
  });
});

describe("sign out and the hosted session", () => {
  it("goes to the logout endpoint after a confirmed revoke", async () => {
    const h = harness(signedInBody);
    h.persistent.setItem(REFRESH_KEY, "r");
    await h.session.start("", () => undefined);
    await h.session.signOut();
    const url = new URL(h.navigated.at(-1) ?? "");
    expect(url.origin + url.pathname).toBe("https://auth.example/logout");
    expect(url.searchParams.get("client_id")).toBe("client-1");
    expect(url.searchParams.get("logout_uri")).toBe("https://dash.example/");
  });

  it("stays put and says so in one line when the revoke fails", async () => {
    const h = harness((call) =>
      call.url.endsWith("/oauth2/revoke") ? new Response("", { status: 500 }) : signedInBody(),
    );
    h.persistent.setItem(REFRESH_KEY, "r");
    await h.session.start("", () => undefined);
    await h.session.signOut();
    expect(h.navigated).toEqual([]);
    expect(h.persistent.getItem(REFRESH_KEY)).toBeNull();
    const state = h.session.state;
    expect(state).toMatchObject({ kind: "signedOut", reason: "loggedOut" });
    expect(state.kind === "signedOut" ? state.message : "").toMatch(/did not confirm/);
  });

  it("signs out when another tab removes the refresh token", async () => {
    const h = harness(signedInBody);
    h.persistent.setItem(REFRESH_KEY, "r");
    await h.session.start("", () => undefined);
    h.session.handleStorage("something-else", null);
    expect(h.session.state.kind).toBe("signedIn");
    h.session.handleStorage(REFRESH_KEY, null);
    expect(h.session.state).toMatchObject({ kind: "signedOut", reason: "loggedOut" });
    expect(h.timers.delays).toEqual([]);
  });
});
