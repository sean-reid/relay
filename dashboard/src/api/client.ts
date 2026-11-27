import type { Session } from "../auth/session.ts";
import type { Budget, Decision, Page, RunDetail, RunEvent, RunRecord } from "./types.ts";
import { budget, decisionPage, eventPage, MalformedError, runDetail, runPage } from "./validate.ts";

export type ApiErrorKind =
  "network" | "unauthorized" | "forbidden" | "not_found" | "throttled" | "malformed" | "server";

export class ApiError extends Error {
  readonly kind: ApiErrorKind;
  readonly status: number;
  readonly code: string | null;
  readonly retryAfterMs: number | null;

  constructor(
    kind: ApiErrorKind,
    status: number,
    message: string,
    code: string | null = null,
    retryAfterMs: number | null = null,
  ) {
    super(message);
    this.name = "ApiError";
    this.kind = kind;
    this.status = status;
    this.code = code;
    this.retryAfterMs = retryAfterMs;
  }
}

export function parseRetryAfter(value: string | null, now: number): number | null {
  if (value === null) return null;
  const trimmed = value.trim();
  if (/^\d+$/.test(trimmed)) return Number(trimmed) * 1000;
  const date = Date.parse(trimmed);
  return Number.isNaN(date) ? null : Math.max(0, date - now);
}

function kindFor(status: number): ApiErrorKind {
  if (status === 401) return "unauthorized";
  if (status === 403) return "forbidden";
  if (status === 404) return "not_found";
  if (status === 429) return "throttled";
  return "server";
}

async function errorFrom(response: Response, now: number): Promise<ApiError> {
  let code: string | null = null;
  let message = `The API answered ${response.status}.`;
  try {
    const body = (await response.json()) as { error?: { code?: unknown; message?: unknown } };
    if (typeof body.error?.code === "string") code = body.error.code;
    if (typeof body.error?.message === "string") message = body.error.message;
  } catch {
    // the body is not the documented error shape; the status says enough
  }
  const retry = parseRetryAfter(response.headers.get("Retry-After"), now);
  return new ApiError(kindFor(response.status), response.status, message, code, retry);
}

export const EVENT_PAGE = 200;
export const DECISION_RUNS = 20;
export const REQUEST_TIMEOUT_MS = 20_000;

type SessionLike = Pick<Session, "token" | "refresh" | "state">;

export class Api {
  private readonly base: string;
  private readonly session: SessionLike;
  private readonly fetcher: typeof fetch;

  constructor(base: string, session: SessionLike, fetcher: typeof fetch = fetch) {
    this.base = base;
    this.session = session;
    this.fetcher = fetcher;
  }

  private async send(
    path: string,
    signal: AbortSignal | undefined,
    retried: boolean,
  ): Promise<Response> {
    const token = await this.session.token();
    if (token === null) {
      if (this.session.state.kind === "signedIn") {
        throw new ApiError("network", 0, "The sign-in could not be renewed just now.");
      }
      throw new ApiError("unauthorized", 401, "You are not signed in.");
    }
    const timeout = AbortSignal.timeout(REQUEST_TIMEOUT_MS);
    let response: Response;
    try {
      response = await this.fetcher(`${this.base}${path}`, {
        headers: { Authorization: `Bearer ${token}`, Accept: "application/json" },
        cache: "no-store",
        signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
      });
    } catch (error) {
      if (signal?.aborted === true) throw error;
      throw new ApiError("network", 0, "The API could not be reached.");
    }
    if (response.status === 401 && !retried) {
      if (await this.session.refresh()) return this.send(path, signal, true);
    }
    return response;
  }

  private async get<T>(
    path: string,
    check: (body: unknown) => T,
    signal?: AbortSignal,
  ): Promise<T> {
    const response = await this.send(path, signal, false);
    if (!response.ok) throw await errorFrom(response, Date.now());
    let body: unknown;
    try {
      body = await response.json();
    } catch {
      if (signal?.aborted === true) throw new DOMException("aborted", "AbortError");
      throw new ApiError(
        "malformed",
        response.status,
        "The API answered with something that is not JSON.",
      );
    }
    try {
      return check(body);
    } catch (error) {
      if (error instanceof MalformedError) {
        throw new ApiError("malformed", response.status, error.message);
      }
      throw error;
    }
  }

  runs(before: string | null, signal?: AbortSignal): Promise<Page<RunRecord>> {
    const query = new URLSearchParams({ limit: "50" });
    if (before !== null) query.set("before", before);
    return this.get(`/runs?${query.toString()}`, runPage, signal);
  }

  run(id: string, signal?: AbortSignal): Promise<RunDetail> {
    return this.get(`/runs/${encodeURIComponent(id)}`, runDetail, signal);
  }

  events(id: string, after: string | null, signal?: AbortSignal): Promise<Page<RunEvent>> {
    const query = new URLSearchParams({ limit: String(EVENT_PAGE) });
    if (after !== null) query.set("after", after);
    return this.get(
      `/runs/${encodeURIComponent(id)}/events?${query.toString()}`,
      eventPage,
      signal,
    );
  }

  budget(month: string | null, signal?: AbortSignal): Promise<Budget> {
    const query = month === null ? "" : `?${new URLSearchParams({ month }).toString()}`;
    return this.get(`/budget${query}`, budget, signal);
  }

  decisions(before: string | null, signal?: AbortSignal): Promise<Page<Decision>> {
    const query = new URLSearchParams({ limit: String(DECISION_RUNS) });
    if (before !== null) query.set("before", before);
    return this.get(`/decisions?${query.toString()}`, decisionPage, signal);
  }
}
