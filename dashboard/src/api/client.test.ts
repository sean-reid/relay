import { describe, expect, it, vi } from "vitest";
import { Api, ApiError } from "./client.ts";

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
    const detail = await api({ run, tasks: [], candidate: null, pull_request: null }).run("r");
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
