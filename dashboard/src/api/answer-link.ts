import { ApiError, errorFrom, REQUEST_TIMEOUT_MS } from "./client.ts";
import { list, MalformedError, obj, strings } from "./shape.ts";

const ANSWERERS = ["owner", "default", "relay"] as const;
export type Answerer = (typeof ANSWERERS)[number];

export interface LinkQuestion {
  task_id: string;
  kind: string;
  text: string;
  choices: string[];
  default?: { choice: string; at: string };
  answered?: { answer: string; by: Answerer };
}

export interface LinkPage {
  question: LinkQuestion;
  option?: { index: number };
}

export interface LinkAnswer {
  answer: string;
  drops: boolean;
}

export type LinkFailure =
  | "unknown"
  | "expired"
  | "answered"
  | "changed"
  | "login"
  | "invalid"
  | "throttled"
  | "network"
  | "server";

const CODES: Record<string, LinkFailure> = {
  unknown_link: "unknown",
  unknown_question: "unknown",
  unknown_run: "unknown",
  link_expired: "expired",
  already_answered: "answered",
  question_changed: "changed",
  needs_login: "login",
  invalid_choice: "invalid",
};

export function failureOf(error: unknown): LinkFailure {
  if (!(error instanceof ApiError)) return "server";
  if (error.kind === "network") return "network";
  if (error.kind === "throttled") return "throttled";
  return (error.code === null ? undefined : CODES[error.code]) ?? "server";
}

/** The token of an answer link's address, or null when the path is not one. */
export function answerToken(pathname: string): string | null {
  const found = /^\/a\/([A-Za-z0-9._-]{1,1024})\/?$/.exec(pathname);
  return found?.[1] ?? null;
}

export function linkPage(value: unknown): LinkPage {
  const body = obj(value, "an answer link");
  const found = obj(body["question"], "an answer link");
  strings(found, ["task_id", "kind", "text"], "an answer link");
  for (const choice of list(found["choices"], "an answer link")) {
    if (typeof choice !== "string") throw new MalformedError("an answer link");
  }
  if (found["default"] !== undefined) {
    strings(obj(found["default"], "an answer link"), ["choice", "at"], "an answer link");
  }
  if (found["answered"] !== undefined) {
    const answered = obj(found["answered"], "an answer link");
    strings(answered, ["answer", "by"], "an answer link");
    if (!(ANSWERERS as readonly unknown[]).includes(answered["by"])) {
      throw new MalformedError("an answer link");
    }
  }
  const picked = body["option"];
  if (picked !== undefined) {
    const index = obj(picked, "an answer link")["index"];
    const choices = found["choices"] as string[];
    if (!Number.isInteger(index) || (index as number) < 0 || (index as number) >= choices.length) {
      throw new MalformedError("an answer link");
    }
    return {
      question: found as unknown as LinkQuestion,
      option: { index: index as number },
    };
  }
  return { question: found as unknown as LinkQuestion };
}

export function linkAnswer(value: unknown): LinkAnswer {
  const body = obj(value, "an answer");
  strings(body, ["answer"], "an answer");
  if (typeof body["drops"] !== "boolean") throw new MalformedError("an answer");
  return { answer: body["answer"] as string, drops: body["drops"] };
}

/** The two routes of an answer link. They need no sign-in: the token in the path is the proof. */
export class AnswerLinkApi {
  private readonly base: string;
  private readonly fetcher: typeof fetch;

  constructor(base: string, fetcher: typeof fetch = fetch) {
    this.base = base;
    this.fetcher = fetcher;
  }

  private async call<T>(
    path: string,
    check: (body: unknown) => T,
    body?: { choice_index: number },
  ): Promise<T> {
    let response: Response;
    try {
      response = await this.fetcher(`${this.base}/a/${path}`, {
        method: body === undefined ? "GET" : "POST",
        headers: {
          Accept: "application/json",
          ...(body === undefined ? {} : { "Content-Type": "application/json" }),
        },
        body: body === undefined ? null : JSON.stringify(body),
        cache: "no-store",
        referrerPolicy: "no-referrer",
        signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS),
      });
    } catch {
      throw new ApiError("network", 0, "The API could not be reached.");
    }
    if (!response.ok) throw await errorFrom(response, Date.now());
    try {
      return check(await response.json());
    } catch (error) {
      if (error instanceof MalformedError) {
        throw new ApiError("malformed", response.status, error.message);
      }
      throw new ApiError("malformed", response.status, "The API answered with something else.");
    }
  }

  show(token: string): Promise<LinkPage> {
    return this.call(encodeURIComponent(token), linkPage);
  }

  async choose(token: string, index: number): Promise<LinkAnswer> {
    if (!Number.isInteger(index) || index < 0) throw new RangeError("a choice is a position");
    return await this.call(`${encodeURIComponent(token)}/choose`, linkAnswer, {
      choice_index: index,
    });
  }
}
