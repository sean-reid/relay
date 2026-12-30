import type { Session } from "../auth/session.ts";
import type {
  AnswerResult,
  HeldOut,
  Budget,
  Hint,
  Page,
  PublishAnswer,
  QuestionPage,
  RunControl,
  RunDetail,
  RunEvent,
  RunPage,
  StoreControl,
  WorkerStatus,
} from "./types.ts";
import {
  budget,
  eventPage,
  MalformedError,
  publishAnswer,
  runControl,
  runDetail,
  runPage,
  storeControl,
} from "./validate.ts";
import { hintResult } from "./validate-hints.ts";
import { answerResult, heldOut, questionPage } from "./validate-questions.ts";
import { workerStatus } from "./validate-worker.ts";

export type ApiErrorKind =
  | "network"
  | "unauthorized"
  | "forbidden"
  | "not_found"
  | "conflict"
  | "throttled"
  | "malformed"
  | "server";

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
  if (status === 409) return "conflict";
  if (status === 429) return "throttled";
  return "server";
}

export async function errorFrom(response: Response, now: number): Promise<ApiError> {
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
export const QUESTION_PAGE = 50;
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
    body?: unknown,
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
        method: body === undefined ? "GET" : "POST",
        headers: {
          Authorization: `Bearer ${token}`,
          Accept: "application/json",
          ...(body === undefined || body === null ? {} : { "Content-Type": "application/json" }),
        },
        body: body === undefined || body === null ? null : JSON.stringify(body),
        cache: "no-store",
        signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
      });
    } catch (error) {
      if (signal?.aborted === true) throw error;
      throw new ApiError("network", 0, "The API could not be reached.");
    }
    if (response.status === 401 && !retried) {
      if (await this.session.refresh()) return this.send(path, signal, true, body);
    }
    return response;
  }

  private async call<T>(
    path: string,
    check: (body: unknown) => T,
    signal?: AbortSignal,
    body?: unknown,
  ): Promise<T> {
    const response = await this.send(path, signal, false, body);
    if (!response.ok) throw await errorFrom(response, Date.now());
    let answer: unknown;
    try {
      answer = await response.json();
    } catch {
      if (signal?.aborted === true) throw new DOMException("aborted", "AbortError");
      throw new ApiError(
        "malformed",
        response.status,
        "The API answered with something that is not JSON.",
      );
    }
    try {
      return check(answer);
    } catch (error) {
      if (error instanceof MalformedError) {
        throw new ApiError("malformed", response.status, error.message);
      }
      throw error;
    }
  }

  runs(before: string | null, signal?: AbortSignal): Promise<RunPage> {
    const query = new URLSearchParams({ limit: "50" });
    if (before !== null) query.set("before", before);
    return this.call(`/runs?${query.toString()}`, runPage, signal);
  }

  run(id: string, signal?: AbortSignal): Promise<RunDetail> {
    return this.call(`/runs/${encodeURIComponent(id)}`, runDetail, signal);
  }

  /** Asks for the run to be published, as seen at `version`. Throws a conflict if it moved. */
  publish(id: string, version: number, signal?: AbortSignal): Promise<PublishAnswer> {
    return this.call(`/runs/${encodeURIComponent(id)}/publish`, publishAnswer, signal, {
      expected_version: version,
    });
  }

  /** Asks for the run to pause. The controller applies it at its next step. */
  pauseRun(id: string, signal?: AbortSignal): Promise<RunControl> {
    return this.call(`/runs/${encodeURIComponent(id)}/pause`, runControl, signal, null);
  }

  resumeRun(id: string, signal?: AbortSignal): Promise<RunControl> {
    return this.call(`/runs/${encodeURIComponent(id)}/resume`, runControl, signal, null);
  }

  cancelRun(id: string, signal?: AbortSignal): Promise<RunControl> {
    return this.call(`/runs/${encodeURIComponent(id)}/cancel`, runControl, signal, null);
  }

  storeControl(signal?: AbortSignal): Promise<StoreControl> {
    return this.call("/control", storeControl, signal);
  }

  pauseStore(signal?: AbortSignal): Promise<StoreControl> {
    return this.call("/control/pause", storeControl, signal, null);
  }

  resumeStore(signal?: AbortSignal): Promise<StoreControl> {
    return this.call("/control/resume", storeControl, signal, null);
  }

  /** The questions waiting for an answer, oldest first, across runs. */
  questions(before: string | null, signal?: AbortSignal): Promise<QuestionPage> {
    const query = new URLSearchParams({ limit: String(QUESTION_PAGE) });
    if (before !== null) query.set("before", before);
    return this.call(`/questions?${query.toString()}`, questionPage, signal);
  }

  /** The held-out tests or output lines behind a stuck question, by failing check. */
  heldOut(runId: string, questionId: string, signal?: AbortSignal): Promise<HeldOut> {
    const path = `/runs/${encodeURIComponent(runId)}/questions/${encodeURIComponent(questionId)}/held-out`;
    return this.call(path, heldOut, signal);
  }

  /** Answers a question as seen at `version`. Throws a conflict if it moved or was answered. */
  answer(
    runId: string,
    questionId: string,
    text: string,
    version: number,
    signal?: AbortSignal,
  ): Promise<AnswerResult> {
    const path = `/runs/${encodeURIComponent(runId)}/questions/${encodeURIComponent(questionId)}/answer`;
    return this.call(path, answerResult, signal, { answer: text, expected_version: version });
  }

  /** Gives a task a hint. It reaches the task's next attempt, not one that is running. */
  hint(runId: string, taskId: string, text: string, signal?: AbortSignal): Promise<Hint> {
    const path = `/runs/${encodeURIComponent(runId)}/tasks/${encodeURIComponent(taskId)}/hints`;
    return this.call(path, hintResult, signal, { text });
  }

  /** The kept tail of what a check of an attempt wrote. Not found when none was kept. */
  async checkLog(
    runId: string,
    taskId: string,
    attempt: number,
    checkId: string,
    signal?: AbortSignal,
  ): Promise<string> {
    const path = `/runs/${encodeURIComponent(runId)}/tasks/${encodeURIComponent(taskId)}/attempts/${attempt}/checks/${encodeURIComponent(checkId)}/log`;
    const response = await this.send(path, signal, false);
    if (!response.ok) throw await errorFrom(response, Date.now());
    try {
      return await response.text();
    } catch (error) {
      if (signal?.aborted === true) throw error;
      throw new ApiError("network", 0, "The API could not be reached.");
    }
  }

  events(id: string, after: string | null, signal?: AbortSignal): Promise<Page<RunEvent>> {
    const query = new URLSearchParams({ limit: String(EVENT_PAGE) });
    if (after !== null) query.set("after", after);
    return this.call(
      `/runs/${encodeURIComponent(id)}/events?${query.toString()}`,
      eventPage,
      signal,
    );
  }

  /** What the worker is doing, as the store's lifecycle record shows it. */
  worker(signal?: AbortSignal): Promise<WorkerStatus> {
    return this.call("/worker", workerStatus, signal);
  }

  budget(month: string | null, signal?: AbortSignal): Promise<Budget> {
    const query = month === null ? "" : `?${new URLSearchParams({ month }).toString()}`;
    return this.call(`/budget${query}`, budget, signal);
  }
}
