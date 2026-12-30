import { describe, expect, it, vi } from "vitest";
import { Api, ApiError } from "./client.ts";

const session = {
  token: () => Promise.resolve("t"),
  refresh: () => Promise.resolve(false),
  state: { kind: "signedIn", email: "o@x" } as const,
};

interface Sent {
  url: string;
  init: RequestInit;
}

function recording(body: unknown, status = 202): { api: Api; sent: Sent[] } {
  const sent: Sent[] = [];
  const fetcher: typeof fetch = (url, init) => {
    sent.push({ url: typeof url === "string" ? url : "", init: init ?? {} });
    return Promise.resolve(new Response(JSON.stringify(body), { status }));
  };
  return { api: new Api("https://api.example", session, fetcher), sent };
}

const run = {
  run_id: "r-1",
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

const owner = { kind: "owner", id: "o" };
const control = {
  schema_version: "1.0",
  run_id: "r-1",
  wanted: "paused",
  requested_by: owner,
  requested_at: "2026-11-27T09:00:00Z",
  version: 0,
  pending: true,
};
const store = {
  schema_version: "1.0",
  paused: true,
  changed_by: owner,
  changed_at: "2026-11-27T09:00:00Z",
  spans: [["2026-11-27T09:00:00Z", null]],
  version: 1,
};

describe("the run control calls", () => {
  it.each([
    ["pauseRun", "pause"],
    ["resumeRun", "resume"],
    ["cancelRun", "cancel"],
  ] as const)("%s posts to the run with no body", async (method, path) => {
    const { api, sent } = recording(control);
    const answer = await api[method]("r-1");
    expect(answer.pending).toBe(true);
    expect(sent).toHaveLength(1);
    expect(sent[0]?.url).toBe(`https://api.example/runs/r-1/${path}`);
    expect(sent[0]?.init.method).toBe("POST");
    expect(sent[0]?.init.body).toBeNull();
    expect(new Headers(sent[0]?.init.headers).get("Content-Type")).toBeNull();
  });

  it("reads a 200 for a request that was already made", async () => {
    const { api } = recording({ ...control, pending: false }, 200);
    expect((await api.pauseRun("r-1")).pending).toBe(false);
  });

  it("keeps the code of a conflict", async () => {
    const body = { error: { code: "run_finished", message: "The run has ended." } };
    const { api } = recording(body, 409);
    const failure = await api.cancelRun("r-1").catch((error: unknown) => error);
    expect(failure).toBeInstanceOf(ApiError);
    expect((failure as ApiError).kind).toBe("conflict");
    expect((failure as ApiError).code).toBe("run_finished");
  });

  it.each([
    ["a wish the page does not know", { ...control, wanted: "stopped" }],
    ["a pending that is not a boolean", { ...control, pending: "yes" }],
    ["a missing pending", { ...control, pending: undefined }],
    ["a version below zero", { ...control, version: -1 }],
    ["a requester without an id", { ...control, requested_by: { kind: "owner" } }],
  ])("refuses an answer with %s", async (_name, body) => {
    const { api } = recording(body);
    const failure = await api.pauseRun("r-1").catch((error: unknown) => error);
    expect((failure as ApiError).kind).toBe("malformed");
  });
});

describe("the store control calls", () => {
  it("reads the switch with a GET", async () => {
    const { api, sent } = recording(store, 200);
    const held = await api.storeControl();
    expect(held.paused).toBe(true);
    expect(sent[0]?.url).toBe("https://api.example/control");
    expect(sent[0]?.init.method).toBe("GET");
  });

  it.each([
    ["pauseStore", "pause"],
    ["resumeStore", "resume"],
  ] as const)("%s posts with no body", async (method, path) => {
    const { api, sent } = recording(store);
    await api[method]();
    expect(sent[0]?.url).toBe(`https://api.example/control/${path}`);
    expect(sent[0]?.init.method).toBe("POST");
    expect(sent[0]?.init.body).toBeNull();
  });

  it("accepts a closed span and a switch that was never set", async () => {
    const closed = {
      ...store,
      paused: false,
      spans: [["2026-11-27T08:00:00Z", "2026-11-27T09:00:00Z"]],
    };
    expect((await recording(closed, 200).api.storeControl()).spans).toHaveLength(1);
    const never = { ...store, paused: false, spans: [] };
    expect((await recording(never, 200).api.storeControl()).spans).toEqual([]);
  });

  it.each([
    ["paused as a string", { ...store, paused: "true" }],
    ["spans that are not a list", { ...store, spans: {} }],
    ["a span with one end", { ...store, spans: [["2026-11-27T09:00:00Z"]] }],
    ["a span with three ends", { ...store, spans: [["a", "b", "c"]] }],
    ["a span start that is null", { ...store, spans: [[null, null]] }],
    ["a changer without a kind", { ...store, changed_by: { id: "o" } }],
    ["a missing time", { ...store, changed_at: undefined }],
  ])("refuses %s", async (_name, body) => {
    const failure = await recording(body, 200)
      .api.storeControl()
      .catch((error: unknown) => error);
    expect((failure as ApiError).kind).toBe("malformed");
  });
});

describe("run detail with a control", () => {
  const base = { run, tasks: [], candidate: null, pull_request: null };
  const read = (body: unknown) => recording(body, 200).api.run("r-1");

  it("reads a control and the damaged flag", async () => {
    const detail = await read({ ...base, control, control_damaged: false });
    expect(detail.control?.wanted).toBe("paused");
    expect(detail.control?.pending).toBe(true);
    expect(detail.control_damaged).toBe(false);
    const damaged = await read({ ...base, control: null, control_damaged: true });
    expect(damaged.control_damaged).toBe(true);
  });

  it("reads a missing control as none and a missing flag as false", async () => {
    const detail = await read(base);
    expect(detail.control).toBeNull();
    expect(detail.control_damaged).toBe(false);
  });

  it("refuses a flag that is not a boolean", async () => {
    const failure = await read({ ...base, control_damaged: "yes" }).catch(
      (error: unknown) => error,
    );
    expect((failure as ApiError).kind).toBe("malformed");
  });

  it("shows a control with the wrong shape as damaged, warns once, and keeps the rest", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    for (const bad of [{ ...control, wanted: "stopped" }, { ...control, pending: 1 }, "x", []]) {
      warn.mockClear();
      const detail = await read({ ...base, control: bad });
      expect(detail.control, JSON.stringify(bad)).toBeNull();
      expect(detail.control_damaged, JSON.stringify(bad)).toBe(true);
      expect(detail.run.run_id).toBe("r-1");
      expect(warn).toHaveBeenCalledTimes(1);
    }
    warn.mockRestore();
  });
});

describe("the worker status call", () => {
  const status = {
    state: "asleep",
    since: "2026-12-01T10:00:00Z",
    step: null,
    wake_at: null,
    reason: "idle",
    last_seen: null,
    alert: { kind: "start_failed", at: "2026-12-01T10:05:00Z" },
  };

  it("reads the status with a GET", async () => {
    const { api, sent } = recording(status, 200);
    const read = await api.worker();
    expect(read.state).toBe("asleep");
    expect(read.alert?.kind).toBe("start_failed");
    expect(sent[0]?.url).toBe("https://api.example/worker");
    expect(sent[0]?.init.method).toBe("GET");
  });

  it("reads a starting worker with or without the late flag, and a damaged reason", async () => {
    const starting = { ...status, state: "starting", reason: null, alert: null };
    expect((await recording({ ...starting, late: true }, 200).api.worker()).late).toBe(true);
    expect((await recording(starting, 200).api.worker()).state).toBe("starting");
    expect((await recording({ ...status, reason: "damaged" }, 200).api.worker()).reason).toBe(
      "damaged",
    );
  });

  it("reads the slots and the waits when the API sends them, and without them", async () => {
    const working = { ...status, state: "working", reason: null, alert: null };
    const slot = {
      run_id: "r",
      step: "carry",
      started_at: "2026-12-01T10:00:00Z",
      limit_seconds: 60,
    };
    const wait = { run_id: "w", reason: "waiting for a slot: 1 running, none ahead", since: "x" };
    const read = await recording({ ...working, slots: [slot], waiting: [wait] }, 200).api.worker();
    expect(read.slots).toEqual([slot]);
    expect(read.waiting).toEqual([wait]);
    expect((await recording(working, 200).api.worker()).slots).toBeUndefined();
  });

  it.each([
    [
      "a slot without a limit",
      { ...status, state: "working", slots: [{ run_id: "r", step: "carry", started_at: "x" }] },
    ],
    ["slots that are not a list", { ...status, slots: "none" }],
    ["a wait without a reason", { ...status, waiting: [{ run_id: "w", since: "x" }] }],
    [
      "a slot whose task is a number",
      {
        ...status,
        state: "working",
        slots: [{ run_id: "r", task_id: 3, step: "carry", started_at: "x", limit_seconds: 60 }],
      },
    ],
    [
      "a wait whose task is a number",
      { ...status, waiting: [{ run_id: "w", task_id: 3, reason: "full", since: "x" }] },
    ],
    ["a late flag that is not a boolean", { ...status, state: "starting", late: "yes" }],
    ["a state it does not know", { ...status, state: "dreaming" }],
    ["a reason it does not know", { ...status, reason: "bored" }],
    ["a time that is a number", { ...status, since: 3 }],
    ["an alert without a time", { ...status, alert: { kind: "start_failed" } }],
    ["no object at all", []],
  ])("refuses %s", async (_name, body) => {
    const failure = await recording(body, 200)
      .api.worker()
      .catch((error: unknown) => error);
    expect((failure as ApiError).kind).toBe("malformed");
  });
});
