import { describe, expect, it, vi } from "vitest";
import { Api, ApiError } from "./client.ts";
import type { RunDetail } from "./types.ts";

const session = {
  token: () => Promise.resolve("t"),
  refresh: () => Promise.resolve(false),
  state: { kind: "signedIn", email: "o@x" } as const,
};

function api(body: unknown, status = 200): Api {
  const fetcher: typeof fetch = () =>
    Promise.resolve(
      new Response(typeof body === "string" ? body : JSON.stringify(body), { status }),
    );
  return new Api("https://api.example", session, fetcher);
}

const run = {
  run_id: "r-12345678",
  project_id: "p",
  repository: "o/r",
  source_commit: "a".repeat(40),
  target_branch: "main",
  budget_total_usd: "1.00",
  state: "running",
  submitted_at: "2026-11-26T10:00:00Z",
  updated_at: "2026-11-26T10:00:00Z",
  deadline_at: "2026-11-26T20:00:00Z",
};

const summary = {
  run_id: "r-12345678",
  tasks: {
    pending: 0,
    ready: 0,
    running: 1,
    verifying: 0,
    blocked: 0,
    splitting: 0,
    accepted: 2,
    failed: 0,
    cancelled: 0,
  },
  attempts: 3,
  settled_usd: "0.0792",
  blocker: null,
  updated_at: "2026-11-26T10:00:00Z",
};

async function kindOf(promise: Promise<unknown>): Promise<string> {
  try {
    await promise;
    return "none";
  } catch (error) {
    return error instanceof ApiError ? error.kind : "other";
  }
}

describe("Api response checks", () => {
  it("returns a well-formed run list, even with a state it does not know", async () => {
    const item = { run: { ...run, state: "brand_new" }, summary: null };
    const page = await api({ items: [item], next: null }).runs(null);
    expect(page.items[0]?.run.state).toBe("brand_new");
    expect(page.items[0]?.summary).toBeNull();
  });

  it("returns a run's summary beside it, with a blocker or without", async () => {
    const items = [
      { run, summary },
      {
        run: { ...run, run_id: "r-2" },
        summary: { ...summary, run_id: "r-2", blocker: "api blocked" },
      },
    ];
    const page = await api({ items, next: null }).runs(null);
    expect(page.items.map((item) => item.summary?.blocker)).toEqual([null, "api blocked"]);
    expect(page.items[0]?.summary?.tasks.accepted).toBe(2);
  });

  it("lists the run and shows no summary when the summary is not one it understands", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    const items = [{ run, summary: { ...summary, attempts: "3" } }, { run }];
    const page = await api({ items, next: null }).runs(null);
    expect(page.items.map((item) => item.summary)).toEqual([null, null]);
    warn.mockRestore();
  });

  it("raises a malformed error for each wrong run list", async () => {
    for (const body of [
      { items: "nope", next: null },
      { items: [], next: 3 },
      { next: null },
      { items: [{ run: { ...run, state: 5 }, summary: null }], next: null },
      { items: [run], next: null },
      [],
      "not json",
    ]) {
      expect(await kindOf(api(body).runs(null)), JSON.stringify(body)).toBe("malformed");
    }
  });

  it("raises a malformed error for a run detail without tasks or run", async () => {
    expect(await kindOf(api({ run, candidate: null, pull_request: null }).run("r"))).toBe(
      "malformed",
    );
    expect(await kindOf(api({ tasks: [], candidate: null, pull_request: null }).run("r"))).toBe(
      "malformed",
    );
    expect(
      await kindOf(api({ run, tasks: [{ id: 1 }], candidate: null, pull_request: null }).run("r")),
    ).toBe("malformed");
  });

  it("accepts a detail with no tasks and no candidate", async () => {
    const detail = (await api({ run, tasks: [], candidate: null, pull_request: null }).run(
      "r",
    )) as RunDetail;
    expect(detail.tasks).toEqual([]);
  });

  it("raises a malformed error for events without items", async () => {
    expect(await kindOf(api({ next: "x" }).events("r", null))).toBe("malformed");
  });

  it("keeps the HTTP error kinds for non-200 answers", async () => {
    expect(await kindOf(api({ message: "Forbidden" }, 403).runs(null))).toBe("forbidden");
    expect(await kindOf(api({}, 503).runs(null))).toBe("server");
  });

  it("reports a stalled renewal as a network problem, not a sign-out", async () => {
    const stalled = new Api(
      "https://api.example",
      { ...session, token: () => Promise.resolve(null) },
      () => Promise.reject(new Error("unused")),
    );
    expect(await kindOf(stalled.runs(null))).toBe("network");
  });
});

const request = {
  run_id: "r-12345678",
  requested_by: { kind: "owner", id: "o" },
  requested_at: "2026-11-27T09:00:00Z",
  run_version: 4,
  problem: null,
  attempted_at: null,
};

describe("Api.publish", () => {
  it("posts the version the page saw and reads the answer", async () => {
    let sent: { url: string; init: RequestInit | undefined } | null = null;
    const fetcher: typeof fetch = (url, init) => {
      sent = { url: typeof url === "string" ? url : "", init };
      return Promise.resolve(
        new Response(JSON.stringify({ run, publish_request: request }), { status: 202 }),
      );
    };
    const answer = await new Api("https://api.example", session, fetcher).publish("r-1", 4);
    expect(answer.publish_request.run_version).toBe(4);
    expect(sent).not.toBeNull();
    const seen = sent as unknown as { url: string; init: RequestInit };
    expect(seen.url).toBe("https://api.example/runs/r-1/publish");
    expect(seen.init.method).toBe("POST");
    expect(seen.init.body).toBe(JSON.stringify({ expected_version: 4 }));
    expect(new Headers(seen.init.headers).get("Content-Type")).toBe("application/json");
  });

  it("keeps the code of a conflict, and refuses an answer without a request", async () => {
    const stale = {
      error: { code: "stale_version", message: "The record moved since it was read." },
    };
    const failure = await api(stale, 409)
      .publish("r", 1)
      .catch((error: unknown) => error);
    expect(failure).toBeInstanceOf(ApiError);
    expect((failure as ApiError).kind).toBe("conflict");
    expect((failure as ApiError).code).toBe("stale_version");
    expect(await kindOf(api({ run }, 202).publish("r", 1))).toBe("malformed");
  });
});

describe("run detail with a publish request", () => {
  const base = { run, tasks: [], candidate: null, pull_request: null };

  it("reads a request, and treats a missing one as none", async () => {
    const asked = (await api({ ...base, publish_request: request }).run("r")) as RunDetail;
    expect(asked.publish_request?.requested_at).toBe(request.requested_at);
    const unasked = (await api({ ...base, publish_request: null }).run("r")) as RunDetail;
    expect(unasked.publish_request).toBeNull();
    expect(((await api(base).run("r")) as RunDetail).publish_request).toBeNull();
  });

  it("drops a request with the wrong shape, warns once, and keeps the rest", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    for (const bad of [
      { ...request, problem: 3 },
      { ...request, requested_at: 5 },
      { ...request, run_version: -1 },
      { ...request, run_version: 1.5 },
      { ...request, run_version: "4" },
      { ...request, requested_by: { kind: "owner" } },
      "x",
      [],
    ]) {
      warn.mockClear();
      const detail = (await api({ ...base, publish_request: bad }).run("r")) as RunDetail;
      expect(detail.publish_request, JSON.stringify(bad)).toBeNull();
      expect(detail.run.run_id).toBe(run.run_id);
      expect(warn).toHaveBeenCalledTimes(1);
    }
    warn.mockRestore();
  });
});

describe("Api.checkLog", () => {
  it("asks for the check's log with the token and returns the text as it is", async () => {
    const asked: { url: string; auth: string | null }[] = [];
    const fetcher: typeof fetch = (url, init) => {
      asked.push({
        url: url as string,
        auth: new Headers(init?.headers).get("Authorization"),
      });
      return Promise.resolve(new Response("<b>not json</b>\n"));
    };
    const client = new Api("https://api.example", session, fetcher);
    expect(await client.checkLog("r-1", "api", 2, "api-report")).toBe("<b>not json</b>\n");
    expect(asked).toEqual([
      {
        url: "https://api.example/runs/r-1/tasks/api/attempts/2/checks/api-report/log",
        auth: "Bearer t",
      },
    ]);
  });

  it("raises the API's error for a log that is not kept", async () => {
    const body = { error: { code: "no_log", message: "No log of that check is kept." } };
    const failure = api(body, 404).checkLog("r-1", "api", 1, "c");
    await expect(failure).rejects.toMatchObject({ kind: "not_found", code: "no_log" });
  });
});

describe("a damaged run's answer", () => {
  const answer = {
    run: { run_id: "r", state: "damaged" },
    unreadable: { part: "record", state: null, cancel: false },
    control: null,
    control_damaged: false,
  };

  it("is read with only the run id", async () => {
    expect(await api(answer).run("r")).toEqual(answer);
  });

  it("is malformed when it does not say what could not be read", async () => {
    const without = { ...answer, unreadable: undefined };
    expect(await kindOf(api(without).run("r"))).toBe("malformed");
  });
});
