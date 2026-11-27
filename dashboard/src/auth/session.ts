import type { Config } from "../config.ts";
import { beginAuthorization, readCallback, type Pending } from "./pkce.ts";
import {
  claims,
  exchangeCode,
  refreshTokens,
  revokeToken,
  TokenError,
  type Tokens,
} from "./tokens.ts";

export const REFRESH_KEY = "relay.refresh";
export const PENDING_KEY = "relay.pending";
const LEAD_CAP_MS = 60_000;
const RETRY_FIRST_MS = 5_000;
const RETRY_MAX_MS = 60_000;

export interface KeyValue {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
  removeItem(key: string): void;
}

export interface Timers {
  setTimeout(fn: () => void, ms: number): unknown;
  clearTimeout(handle: unknown): void;
}

export type SessionState =
  | { kind: "starting" }
  | { kind: "signedIn"; email: string }
  | { kind: "signedOut"; reason: "none" | "expired" | "error" | "loggedOut"; message: string }
  | { kind: "unreachable"; message: string };

export interface SessionDeps {
  config: Config;
  fetcher: typeof fetch;
  persistent: KeyValue;
  transient: KeyValue;
  now: () => number;
  timers: Timers;
  origin: string;
  navigate: (url: string) => void;
}

export function refreshLeadMs(lifetimeMs: number): number {
  return Math.min(LEAD_CAP_MS, lifetimeMs * 0.2);
}

export function refreshDelayMs(lifetimeMs: number): number {
  return Math.max(0, lifetimeMs - refreshLeadMs(lifetimeMs));
}

export class Session {
  state: SessionState = { kind: "starting" };
  private readonly deps: SessionDeps;
  private readonly listeners = new Set<(state: SessionState) => void>();
  private access: { token: string; expiresAt: number; lifetime: number } | null = null;
  private timer: unknown = null;
  private inflight: Promise<boolean> | null = null;
  private retries = 0;
  private generation = 0;

  constructor(deps: SessionDeps) {
    this.deps = deps;
  }

  get redirectUri(): string {
    return `${this.deps.origin}/`;
  }

  subscribe(listener: (state: SessionState) => void): () => void {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  }

  private set(state: SessionState): void {
    this.state = state;
    for (const listener of [...this.listeners]) listener(state);
  }

  private pending(): Pending | null {
    const raw = this.deps.transient.getItem(PENDING_KEY);
    if (raw === null) return null;
    try {
      return JSON.parse(raw) as Pending;
    } catch {
      return null;
    }
  }

  /** `restore` receives the path to show once a sign-in callback has been read. */
  async start(search: string, restore: (path: string) => void): Promise<void> {
    const pending = this.pending();
    const callback = readCallback(search, pending);
    if (callback.kind === "error") {
      this.deps.transient.removeItem(PENDING_KEY);
      restore("/");
      this.set({ kind: "signedOut", reason: "error", message: callback.message });
      return;
    }
    if (callback.kind === "code" && pending !== null) {
      this.deps.transient.removeItem(PENDING_KEY);
      restore(/^\/(?!\/)/.test(pending.returnTo) ? pending.returnTo : "/");
      try {
        const tokens = await exchangeCode(
          this.deps.config,
          callback.code,
          pending.verifier,
          this.redirectUri,
          this.deps.fetcher,
        );
        if (!this.accept(tokens, pending.nonce)) {
          this.set({
            kind: "signedOut",
            reason: "error",
            message: "The sign-in response could not be verified.",
          });
        }
      } catch (error) {
        this.set({ kind: "signedOut", reason: "error", message: describe(error) });
      }
      return;
    }
    if (this.deps.persistent.getItem(REFRESH_KEY) === null) {
      this.set({ kind: "signedOut", reason: "none", message: "" });
      return;
    }
    await this.refresh();
  }

  async signIn(returnTo: string): Promise<void> {
    const { url, pending } = await beginAuthorization(
      this.deps.config.authUrl,
      this.deps.config.clientId,
      this.deps.config.scopes,
      this.redirectUri,
      returnTo,
    );
    this.deps.transient.setItem(PENDING_KEY, JSON.stringify(pending));
    this.deps.navigate(url);
  }

  get logoutUrl(): string {
    const query = new URLSearchParams({
      client_id: this.deps.config.clientId,
      logout_uri: this.redirectUri,
    });
    return `${this.deps.config.authUrl}/logout?${query.toString()}`;
  }

  async signOut(): Promise<void> {
    const refresh = this.deps.persistent.getItem(REFRESH_KEY);
    this.clear();
    this.set({ kind: "signedOut", reason: "loggedOut", message: "" });
    const revoked =
      refresh === null || (await revokeToken(this.deps.config, refresh, this.deps.fetcher));
    if (revoked) {
      this.deps.navigate(this.logoutUrl);
      return;
    }
    this.set({
      kind: "signedOut",
      reason: "loggedOut",
      message:
        "Signed out here, but the sign-in service did not confirm it. The old token works until it expires.",
    });
  }

  /** Another tab removed the refresh token, so this tab signs out too. */
  handleStorage(key: string | null, newValue: string | null): void {
    if (
      (key === null || key === REFRESH_KEY) &&
      newValue === null &&
      this.state.kind === "signedIn"
    ) {
      this.clear();
      this.set({
        kind: "signedOut",
        reason: "loggedOut",
        message: "You signed out in another tab.",
      });
    }
  }

  /** A usable access token, refreshing first when it is missing or close to expiry. */
  async token(): Promise<string | null> {
    const held = this.access;
    if (held !== null && this.deps.now() < held.expiresAt - refreshLeadMs(held.lifetime)) {
      return held.token;
    }
    if (this.deps.persistent.getItem(REFRESH_KEY) === null) return null;
    await this.refresh();
    return this.access?.token ?? null;
  }

  /** Called when the page becomes visible again, after timers may have been throttled. */
  async wake(): Promise<void> {
    if (this.state.kind !== "signedIn") return;
    await this.token();
  }

  refresh(): Promise<boolean> {
    this.inflight ??= this.runRefresh().finally(() => {
      this.inflight = null;
    });
    return this.inflight;
  }

  private async runRefresh(): Promise<boolean> {
    const refresh = this.deps.persistent.getItem(REFRESH_KEY);
    if (refresh === null) {
      this.expire();
      return false;
    }
    const generation = this.generation;
    try {
      const tokens = await refreshTokens(this.deps.config, refresh, this.deps.fetcher);
      if (generation !== this.generation) return false;
      if (!this.accept(tokens, null)) {
        this.expire();
        return false;
      }
      return true;
    } catch (error) {
      if (generation !== this.generation) return false;
      if (error instanceof TokenError && error.rejected) {
        this.expire();
        return false;
      }
      this.retries += 1;
      const wait = Math.min(RETRY_MAX_MS, RETRY_FIRST_MS * 2 ** (this.retries - 1));
      console.debug("token refresh failed, retrying in", wait, "ms");
      if (this.state.kind === "starting") {
        this.set({ kind: "unreachable", message: describe(error) });
      }
      this.schedule(wait);
      return false;
    }
  }

  private accept(tokens: Tokens, nonce: string | null): boolean {
    let email = this.state.kind === "signedIn" ? this.state.email : "";
    if (tokens.idToken !== null) {
      const id = claims(tokens.idToken);
      if (nonce !== null && id["nonce"] !== nonce) return false;
      if (typeof id["email"] === "string") email = id["email"];
    } else if (nonce !== null) {
      return false;
    }
    const lifetime = tokens.expiresInSeconds * 1000;
    this.access = {
      token: tokens.accessToken,
      expiresAt: this.deps.now() + lifetime,
      lifetime,
    };
    if (tokens.refreshToken !== null)
      this.deps.persistent.setItem(REFRESH_KEY, tokens.refreshToken);
    this.retries = 0;
    this.schedule(refreshDelayMs(lifetime));
    this.set({ kind: "signedIn", email });
    return true;
  }

  private schedule(ms: number): void {
    if (this.timer !== null) this.deps.timers.clearTimeout(this.timer);
    this.timer = this.deps.timers.setTimeout(() => {
      this.timer = null;
      void this.refresh();
    }, ms);
  }

  private clear(): void {
    this.generation += 1;
    this.access = null;
    if (this.timer !== null) this.deps.timers.clearTimeout(this.timer);
    this.timer = null;
    this.deps.persistent.removeItem(REFRESH_KEY);
  }

  expire(): void {
    this.clear();
    this.set({
      kind: "signedOut",
      reason: "expired",
      message: "Your session ended. Sign in again to carry on.",
    });
  }
}

function describe(error: unknown): string {
  return error instanceof Error ? error.message : "Sign-in failed.";
}
