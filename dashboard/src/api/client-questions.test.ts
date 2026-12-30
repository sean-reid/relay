import { describe, expect, it, vi } from "vitest";
import { Api, ApiError } from "./client.ts";
import type { RunDetail } from "./types.ts";

const session = {
  token: () => Promise.resolve("t"),
  refresh: () => Promise.resolve(false),
  state: { kind: "signedIn", email: "o@x" } as const,
};

const run = {
  run_id: "r-12345678",
  project_id: "p",
  repository: "o/r",
  source_commit: "a".repeat(40),
  target_branch: "main",
  budget_total_usd: "1.00",
  state: "needs_input",
  submitted_at: "2026-11-26T10:00:00Z",
  updated_at: "2026-11-26T10:00:00Z",
  deadline_at: "2026-11-26T20:00:00Z",
};

const asked = {
  question_id: "api-1-1",
  run_id: run.run_id,
  task_id: "api",
  attempt_id: "api-1",
  kind: "conflict",
  text: "Which wins?",
  choices: [],
  asked_by: "worker",
  asked_at: "2026-11-27T10:00:00Z",
  state: "pending",
  answer: null,
  answered_by: null,
  answered_at: null,
  version: 0,
};

const answered = {
  ...asked,
  state: "answered",
  answer: "x",
  answered_by: { kind: "owner", id: "o" },
  answered_at: "2026-11-27T10:01:00Z",
  version: 1,
};

function spying(body: unknown, status = 200): { api: Api; calls: [string, RequestInit][] } {
  const calls: [string, RequestInit][] = [];
  const fetcher: typeof fetch = (input, init) => {
    calls.push([input instanceof Request ? input.url : input.toString(), init ?? {}]);
    return Promise.resolve(new Response(JSON.stringify(body), { status }));
  };
  return { api: new Api("https://api.example", session, fetcher), calls };
}

describe("questions", () => {
  it("lists the waiting questions with the cursor", async () => {
    const { api, calls } = spying({ items: [], next: null, damaged: [] });
    await api.questions(null);
    await api.questions("abc=");
    expect(calls.map(([url]) => url)).toEqual([
      "https://api.example/questions?limit=50",
      "https://api.example/questions?limit=50&before=abc%3D",
    ]);
    expect(calls[0]?.[1].method).toBe("GET");
  });

  it("posts an answer with the version it was read at, and reads the result", async () => {
    const { api, calls } = spying({ question: answered, drops: false });
    const result = await api.answer("r/1", "api-1-1", "Use <b>A</b>", 0);
    expect(result.drops).toBe(false);
    const [url, init] = calls[0] ?? ["", {}];
    expect(url).toBe("https://api.example/runs/r%2F1/questions/api-1-1/answer");
    expect(init.method).toBe("POST");
    expect(JSON.parse(init.body as string)).toEqual({
      answer: "Use <b>A</b>",
      expected_version: 0,
    });
  });

  it("raises a conflict with the API's code for an answered question", async () => {
    const { api } = spying({ error: { code: "already_answered", message: "answered" } }, 409);
    const error = await api.answer("r", "q", "x", 0).catch((caught: unknown) => caught);
    expect(error).toBeInstanceOf(ApiError);
    expect((error as ApiError).kind).toBe("conflict");
    expect((error as ApiError).code).toBe("already_answered");
  });

  it("raises malformed for an answer the page cannot read", async () => {
    const { api } = spying({ question: answered });
    const error = await api.answer("r", "q", "x", 0).catch((caught: unknown) => caught);
    expect((error as ApiError).kind).toBe("malformed");
  });
});

describe("run detail with questions", () => {
  const base = { run, tasks: [], candidate: null, pull_request: null, publish_request: null };

  it("reads the questions and the damaged list", async () => {
    const { api } = spying({
      ...base,
      questions: [asked, answered],
      damaged: [{ run_id: "r", question_id: "q" }],
    });
    const detail = (await api.run("r")) as RunDetail;
    expect(detail.questions).toHaveLength(2);
    expect(detail.damaged).toEqual([{ run_id: "r", question_id: "q" }]);
  });

  it("degrades a bad part to empty and keeps the run", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    const { api } = spying({ ...base, questions: "x", damaged: 4 });
    const detail = (await api.run("r")) as RunDetail;
    expect([detail.questions, detail.damaged, detail.run.run_id]).toEqual([[], [], run.run_id]);
    warn.mockRestore();
  });

  it("treats the parts as empty when an older API leaves them out", async () => {
    const { api } = spying(base);
    expect(((await api.run("r")) as RunDetail).questions).toEqual([]);
  });
});
