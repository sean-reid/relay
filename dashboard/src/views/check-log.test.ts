import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, type Api } from "../api/client.ts";
import type { CheckRecord, RunDetail } from "../api/types.ts";
import type { Ctx } from "../ctx.ts";
import { FakeNode, page, stubDom } from "../testing/fake-dom.ts";
import { EMPTY_LINE, MISSING_LINE } from "./check-log.ts";
import { runDetailScreen } from "./run-detail.ts";

beforeEach(stubDom);
afterEach(() => {
  vi.unstubAllGlobals();
});

const RUN = "0194f5a0-0000-7000-8000-000000000001";
const SHOW = '[data-key="log:api:1:unit"]';
const TEXT = '[data-key="log-text:api:1:unit"]';
const ALL = '[data-key="log-all:api:1:unit"]';
const RETRY = '[data-key="log-retry:api:1:unit"]';

const failed = (check_id: string, extra: Partial<CheckRecord> = {}): CheckRecord => ({
  check_id,
  outcome: "failed",
  detail: "exit status 1",
  held_out: false,
  ...extra,
});

function detail(checks: CheckRecord[], state: string, updated: string): RunDetail {
  return {
    run: {
      run_id: RUN,
      project_id: "p",
      repository: "o/r",
      source_commit: "a".repeat(40),
      target_branch: "main",
      budget_total_usd: "1.00",
      state: "running",
      version: 4,
      submitted_at: "2026-11-27T09:00:00Z",
      updated_at: updated,
      deadline_at: "2026-11-27T20:00:00Z",
    },
    tasks: [
      {
        id: "api",
        kind: "code",
        depends_on: [],
        environment: "shell@project",
        route_policy: "standard-code@1",
        model_budget_usd: "1.00",
        checks: checks.map((check) => check.check_id),
        record: { state: "failed", blocker: "" },
        attempts: [
          {
            attempt_id: "api-1",
            number: 1,
            state,
            failure_category: "semantic",
            detail: "a check failed",
            checks,
          },
        ],
      },
    ],
    candidate: null,
    pull_request: null,
    publish_request: null,
    control: null,
    control_damaged: false,
    questions: [],
    escalation: null,
    estimate: null,
    carry: null,
    carry_damaged: false,
    breaker: null,
    breaker_damaged: false,
    damaged: [],
    hints: [],
    live: [],
  };
}

async function flush(): Promise<void> {
  for (let turn = 0; turn < 10; turn += 1) await new Promise((resolve) => setTimeout(resolve, 0));
}

async function open(
  checkLog: () => Promise<string>,
  checks: CheckRecord[] = [failed("unit")],
  state = "rejected",
) {
  const signIn = vi.fn(() => Promise.resolve());
  let polls = 0;
  const timers: (() => void)[] = [];
  const read = vi.fn<Api["checkLog"]>(() => checkLog());
  const api = {
    run: () => Promise.resolve(detail(checks, state, `2026-11-27T09:${10 + polls++}:00Z`)),
    storeControl: () => Promise.reject(new Error("none")),
    events: () => Promise.resolve({ items: [], next: null }),
    checkLog: read,
  } as unknown as Api;
  const ctx = {
    api,
    session: { signIn },
    visibility: { hidden: () => false, subscribe: () => () => {} },
    timers: {
      setTimeout: (fn: () => void) => timers.push(fn),
      clearTimeout: () => {},
    },
    now: () => Date.parse("2026-11-27T10:00:00Z"),
  } as unknown as Ctx;
  const screen = runDetailScreen(ctx, RUN);
  await flush();
  const body = screen.el as unknown as FakeNode;
  return {
    read,
    signIn,
    focused: () => page.active?.attributes["data-key"],
    node: (selector: string) => body.querySelector(selector),
    text: () => body.textContent,
    press: async (selector: string) => {
      body.querySelector(selector)?.click();
      await flush();
    },
    poll: async () => {
      timers.pop()?.();
      await flush();
    },
    dispose: () => {
      screen.dispose();
    },
  };
}

const numbered = (count: number): string =>
  Array.from({ length: count }, (_, at) => `line ${at + 1}\n`).join("");

describe("a failed check's output", () => {
  it("is not asked for on load or on a poll", async () => {
    const run = await open(() => Promise.resolve("boom"));
    await run.poll();
    expect(run.node(SHOW)?.textContent).toBe("Show output");
    expect(run.read).not.toHaveBeenCalled();
    run.dispose();
  });

  it("is offered for failed checks of a rejected attempt only, never a withheld one", async () => {
    const checks = [
      failed("unit"),
      failed("secret", { held_out: true }),
      failed("proof", { output_withheld: true }),
      failed("lint", { outcome: "passed" }),
    ];
    const run = await open(() => Promise.resolve("boom"), checks);
    expect(run.node(SHOW)).not.toBeNull();
    expect(run.node('[data-key="log:api:1:secret"]')).toBeNull();
    expect(run.node('[data-key="log:api:1:proof"]')).toBeNull();
    expect(run.node('[data-key="log:api:1:lint"]')).toBeNull();
    await run.press(SHOW);
    expect(run.read.mock.calls.map((call) => call[3])).toEqual(["unit"]);
    run.dispose();

    const accepted = await open(() => Promise.resolve("boom"), [failed("unit")], "accepted");
    expect(accepted.node(SHOW)).toBeNull();
    accepted.dispose();
  });

  it("says it is loading, then shows the text as text", async () => {
    let answer: (text: string) => void = () => {};
    const run = await open(() => new Promise((resolve) => (answer = resolve)));
    await run.press(SHOW);
    expect(run.text()).toContain("Loading output");
    answer("<img src=x onerror=alert(1)>\n");
    await flush();
    expect(run.node(TEXT)?.textContent).toBe("<img src=x onerror=alert(1)>");
    expect(run.node(TEXT)?.children).toEqual([]);
    expect(run.node(ALL)).toBeNull();
    run.dispose();
  });

  it("shows the last 200 lines until Show all", async () => {
    const run = await open(() => Promise.resolve(numbered(201)));
    await run.press(SHOW);
    expect(run.node(TEXT)?.textContent.split("\n")).toHaveLength(200);
    expect(run.node(TEXT)?.textContent.startsWith("line 2\n")).toBe(true);
    expect(run.text()).toContain("Last 200 of 201 lines");
    await run.press(ALL);
    expect(run.node(TEXT)?.textContent.startsWith("line 1\n")).toBe(true);
    expect(run.node(ALL)).toBeNull();
    expect(run.focused()).toBe("log-text:api:1:unit");
    run.dispose();
  });

  it("stays open with what it fetched through polls, and is not fetched again", async () => {
    const run = await open(() => Promise.resolve(numbered(250)));
    await run.press(SHOW);
    await run.press(ALL);
    await run.poll();
    await run.poll();
    expect(run.node(SHOW)?.textContent).toBe("Hide output");
    expect(run.node(TEXT)?.textContent.startsWith("line 1\n")).toBe(true);
    expect(run.read).toHaveBeenCalledTimes(1);

    await run.press(SHOW);
    expect(run.node(TEXT)).toBeNull();
    await run.press(SHOW);
    expect(run.node(TEXT)).not.toBeNull();
    expect(run.read).toHaveBeenCalledTimes(1);
    run.dispose();
  });

  it("goes back to where the block was scrolled when a poll draws it again", async () => {
    const run = await open(() => Promise.resolve("boom"));
    await run.press(SHOW);
    const before = run.node(TEXT) as FakeNode & { scrollTop: number; scrollLeft: number };
    before.scrollTop = 120;
    before.scrollLeft = 30;
    before.listeners["scroll"]?.();
    Object.defineProperty(FakeNode.prototype, "isConnected", { value: true, configurable: true });
    await run.poll();
    const after = run.node(TEXT);
    expect(after).not.toBe(before);
    expect(after).toMatchObject({ scrollTop: 120, scrollLeft: 30 });
    delete (FakeNode.prototype as { isConnected?: boolean }).isConnected;
    run.dispose();
  });

  it("says when the check wrote nothing", async () => {
    const run = await open(() => Promise.resolve(""));
    await run.press(SHOW);
    expect(run.text()).toContain(EMPTY_LINE);
    expect(run.node(TEXT)).toBeNull();
    run.dispose();
  });

  it("says when the output was not kept, and does not ask again", async () => {
    const gone = new ApiError("not_found", 404, "No log of that check is kept.", "no_log");
    const run = await open(() => Promise.reject(gone));
    await run.press(SHOW);
    expect(run.text()).toContain(MISSING_LINE);
    expect(run.node(RETRY)).toBeNull();
    await run.press(SHOW);
    await run.press(SHOW);
    expect(run.read).toHaveBeenCalledTimes(1);
    run.dispose();
  });

  it("offers a retry after a failed fetch, and keeps the error through a poll", async () => {
    let fail = true;
    const run = await open(() =>
      fail
        ? Promise.reject(new ApiError("server", 500, "The API answered 500."))
        : Promise.resolve("boom"),
    );
    await run.press(SHOW);
    await run.poll();
    expect(run.text()).toContain("The output could not be loaded. The API answered 500.");
    expect(run.read).toHaveBeenCalledTimes(1);
    fail = false;
    await run.press(RETRY);
    expect(run.focused()).toBe("log:api:1:unit");
    expect(run.node(TEXT)?.textContent).toBe("boom");
    expect(run.read).toHaveBeenCalledTimes(2);
    run.dispose();
  });

  it("offers sign-in, not a refetch, when the API refuses the token", async () => {
    vi.stubGlobal("location", { pathname: `/runs/${RUN}`, search: "", hash: "" });
    const refused = new ApiError("unauthorized", 401, "You are not signed in.");
    const run = await open(() => Promise.reject(refused));
    await run.press(SHOW);
    expect(run.node(RETRY)?.textContent).toBe("Sign in");
    await run.press(RETRY);
    expect(run.signIn).toHaveBeenCalledTimes(1);
    expect(run.read).toHaveBeenCalledTimes(1);
    run.dispose();
  });
});
