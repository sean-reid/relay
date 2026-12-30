import { describe, expect, it, vi } from "vitest";
import { ApiError } from "./client.ts";
import { AnswerLinkApi, answerToken, failureOf } from "./answer-link.ts";

const page = {
  question: {
    task_id: "api",
    kind: "conflict",
    text: "Which wins?",
    choices: ["Use A", "Use B"],
  },
};

function spying(
  body: unknown,
  status = 200,
): { api: AnswerLinkApi; calls: [string, RequestInit][] } {
  const calls: [string, RequestInit][] = [];
  const fetcher = vi.fn((url: string, init: RequestInit) => {
    calls.push([url, init]);
    return Promise.resolve(
      new Response(JSON.stringify(body), {
        status,
        headers: { "Content-Type": "application/json" },
      }),
    );
  });
  return {
    api: new AnswerLinkApi("https://api.example", fetcher as unknown as typeof fetch),
    calls,
  };
}

describe("answerToken", () => {
  it("reads the token of an answer address and nothing else", () => {
    expect(answerToken("/a/v1.abc_-.def")).toBe("v1.abc_-.def");
    expect(answerToken("/a/v1.abc/")).toBe("v1.abc");
    for (const path of [
      "/",
      "/a",
      "/a/",
      "/questions",
      "/a/x/choose",
      "/b/x",
      "/a/x y",
      `/a/${"x".repeat(1025)}`,
    ]) {
      expect(answerToken(path)).toBeNull();
    }
  });
});

describe("AnswerLinkApi", () => {
  it("shows a question with a GET that carries no credential and no referrer", async () => {
    const { api, calls } = spying(page);
    expect((await api.show("v1.abc.def")).question.choices).toEqual(["Use A", "Use B"]);
    const [url, init] = calls[0] ?? ["", {}];
    expect(url).toBe("https://api.example/a/v1.abc.def");
    expect(init.method).toBe("GET");
    expect(JSON.stringify(init.headers)).not.toMatch(/authorization/i);
    expect(init.referrerPolicy).toBe("no-referrer");
    expect(init.body).toBeNull();
  });

  it("answers with a POST of the index of the choice", async () => {
    const { api, calls } = spying({ answer: "Use B", drops: false });
    expect(await api.choose("v1.abc.def", 1)).toEqual({ answer: "Use B", drops: false });
    const [url, init] = calls[0] ?? ["", {}];
    expect(url).toBe("https://api.example/a/v1.abc.def/choose");
    expect(init.method).toBe("POST");
    expect(init.body).toBe('{"choice_index":1}');
  });

  it("refuses an index that is not a whole number before it sends anything", async () => {
    const { api, calls } = spying({});
    await expect(api.choose("t", -1)).rejects.toThrow();
    await expect(api.choose("t", 0.5)).rejects.toThrow();
    expect(calls).toEqual([]);
  });

  it("reads the default a question takes and refuses one in another shape", async () => {
    const taken = { choice: "Use B", at: "2026-11-27T18:00:00Z" };
    const { api } = spying({ question: { ...page.question, default: taken } });
    expect((await api.show("t")).question.default).toEqual(taken);
    const bad = spying({ question: { ...page.question, default: { choice: 2 } } });
    await expect(bad.api.show("t")).rejects.toMatchObject({ kind: "malformed" });
  });

  it("reads the option an option link names and what an answered question was given", async () => {
    const option = spying({ ...page, option: { index: 1 } });
    expect((await option.api.show("t")).option).toEqual({ index: 1 });
    const done = spying({
      question: { ...page.question, answered: { answer: "Use A", by: "default" } },
    });
    expect((await done.api.show("t")).question.answered).toEqual({
      answer: "Use A",
      by: "default",
    });
    for (const body of [
      { ...page, option: { index: 2 } },
      { ...page, option: { index: -1 } },
      { ...page, option: { index: "1" } },
      { question: { ...page.question, answered: { answer: 1 } } },
      { question: { ...page.question, answered: { answer: "Use A", by: "someone" } } },
    ]) {
      await expect(spying(body).api.show("t")).rejects.toMatchObject({ kind: "malformed" });
    }
  });

  it("reports a body in another shape as malformed", async () => {
    const { api } = spying({ question: { text: 1 } });
    await expect(api.show("t")).rejects.toMatchObject({ kind: "malformed" });
  });

  it("names why the API refused", async () => {
    const cases: [number, string, string][] = [
      [404, "unknown_link", "unknown"],
      [410, "link_expired", "expired"],
      [409, "already_answered", "answered"],
      [409, "question_changed", "changed"],
      [403, "needs_login", "login"],
      [422, "invalid_choice", "invalid"],
      [500, "internal_error", "server"],
    ];
    for (const [status, code, failure] of cases) {
      const { api } = spying({ error: { code, message: "m" } }, status);
      const error = await api.show("t").catch((caught: unknown) => caught);
      expect(error).toBeInstanceOf(ApiError);
      expect(failureOf(error)).toBe(failure);
    }
  });

  it("tells a throttle and an unreachable API apart", async () => {
    const { api } = spying({ error: { code: "x", message: "m" } }, 429);
    expect(failureOf(await api.show("t").catch((caught: unknown) => caught))).toBe("throttled");
    const down = new AnswerLinkApi("https://api.example", () => Promise.reject(new TypeError("x")));
    expect(failureOf(await down.show("t").catch((caught: unknown) => caught))).toBe("network");
  });
});
