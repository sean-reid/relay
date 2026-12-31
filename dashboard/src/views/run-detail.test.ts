import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, type Api } from "../api/client.ts";
import type { DamagedRun, Question, RunDetail } from "../api/types.ts";
import type { Ctx } from "../ctx.ts";
import { FakeNode, page, stubDom } from "../testing/fake-dom.ts";
import { runDetailScreen } from "./run-detail.ts";

beforeEach(stubDom);
afterEach(() => {
  vi.unstubAllGlobals();
});

function detail(state: "running" | "publishing", updated = "2026-11-27T09:10:00Z"): RunDetail {
  return {
    run: {
      run_id: "0194f5a0-0000-7000-8000-000000000001",
      project_id: "p",
      repository: "o/r",
      source_commit: "a".repeat(40),
      target_branch: "main",
      budget_total_usd: "1.00",
      state,
      version: 4,
      submitted_at: "2026-11-27T09:00:00Z",
      updated_at: updated,
      deadline_at: "2026-11-27T20:00:00Z",
    },
    tasks: [],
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

const offline = (): Promise<never> => Promise.reject(new ApiError("network", 0, "offline"));

async function flush(): Promise<void> {
  for (let turn = 0; turn < 10; turn += 1) await new Promise((resolve) => setTimeout(resolve, 0));
}

/** A run page over a fake API whose polls answer with a fresh copy of the run each time. */
async function open(
  state: "running" | "publishing",
  extra: Partial<RunDetail> | DamagedRun = {},
  events: () => Promise<unknown> = () => Promise.resolve({ items: [], next: null }),
) {
  let polls = 0;
  const timers: (() => void)[] = [];
  const api = {
    run: () =>
      Promise.resolve(
        "unreadable" in extra
          ? extra
          : { ...detail(state, `2026-11-27T09:${String(10 + polls++)}:00Z`), ...extra },
      ),
    storeControl: () => Promise.reject(new Error("none")),
    events,
    pauseRun: offline,
    cancelRun: offline,
    publish: offline,
  } as unknown as Api;
  const ctx = {
    api,
    session: { signIn: () => Promise.resolve() },
    visibility: { hidden: () => false, subscribe: () => () => {} },
    timers: {
      setTimeout: (fn: () => void) => timers.push(fn),
      clearTimeout: () => {},
    },
    now: () => Date.parse("2026-11-27T10:00:00Z"),
  } as unknown as Ctx;
  const screen = runDetailScreen(ctx, "0194f5a0-0000-7000-8000-000000000001");
  await flush();
  const body = screen.el as unknown as FakeNode;
  return {
    press: async (key: string) => {
      body.querySelector(key)?.click();
      await flush();
    },
    poll: async () => {
      timers.pop()?.();
      await flush();
    },
    notice: () => body.find((node) => node.className === "notice"),
    banner: () => body.find((node) => node.className === "banner"),
    node: (key: string) => body.querySelector(key),
    has: (key: string) => body.querySelector(key) !== null,
    focused: () => page.active?.attributes["data-key"],
    dispose: () => {
      screen.dispose();
    },
  };
}

const key = (name: string): string => `[data-key="${name}"]`;

describe("the run page's notices", () => {
  it("keeps a failed Pause's notice through a poll that reads the run again", async () => {
    const run = await open("running");
    await run.press(key("pause"));
    expect(run.notice()).not.toBeNull();
    await run.poll();
    await run.poll();
    expect(run.notice()).not.toBeNull();
    run.dispose();
  });

  it("keeps a failed publish's notice through a poll", async () => {
    const run = await open("publishing");
    await run.press(key("publish"));
    await run.press(key("confirm"));
    expect(run.notice()).not.toBeNull();
    await run.poll();
    expect(run.notice()).not.toBeNull();
    run.dispose();
  });

  it("drops a failed Pause's notice when Cancel run is asked", async () => {
    const run = await open("running");
    await run.press(key("pause"));
    expect(run.notice()).not.toBeNull();
    await run.press(key("cancel-run"));
    expect(run.has(key("cancel-group"))).toBe(true);
    expect(run.notice()).toBeNull();
    run.dispose();
  });

  it("drops a failed publish's notice when Publish is asked again", async () => {
    const run = await open("publishing");
    await run.press(key("publish"));
    await run.press(key("confirm"));
    expect(run.notice()).not.toBeNull();
    await run.press(key("publish"));
    expect(run.has(key("confirm-text"))).toBe(true);
    expect(run.notice()).toBeNull();
    run.dispose();
  });
});

const asked = (id: string, at: string, state: "pending" | "answered"): Question => ({
  question_id: id,
  run_id: "0194f5a0-0000-7000-8000-000000000001",
  task_id: "api",
  attempt_id: "api-1",
  kind: "scope",
  text: "Which?",
  choices: [],
  asked_by: "worker",
  asked_at: at,
  state,
  answer: null,
  answered_by: null,
  answered_at: null,
  version: 1,
});

describe("the run page's State card", () => {
  it("links to the oldest open question and counts the open ones", async () => {
    const run = await open("running", {
      questions: [
        asked("new", "2026-11-27T09:30:00Z", "pending"),
        asked("done", "2026-11-27T09:00:00Z", "answered"),
        asked("old", "2026-11-27T09:20:00Z", "pending"),
      ],
    });
    const button = run.node(key("answer"));
    expect(button?.textContent).toBe("Answer 2 questions");
    expect(button?.getAttribute("href")).toBe(
      "/questions#question-0194f5a0-0000-7000-8000-000000000001-old",
    );
    run.dispose();
  });

  it("has no answer button when nothing is open", async () => {
    const run = await open("running");
    expect(run.has(key("answer"))).toBe(false);
    run.dispose();
  });

  it("titles the browser with the project once it is known", async () => {
    const run = await open("running");
    expect(document.title).toBe("p - relay");
    run.dispose();
  });
});

function damaged(over: Partial<DamagedRun["unreadable"]> = {}): DamagedRun {
  const unreadable = { part: "record", state: null, cancel: false, ...over } as const;
  return {
    run:
      unreadable.part === "record"
        ? { run_id: "0194f5a0-0000-7000-8000-000000000001", state: "damaged" }
        : { ...detail("running").run, state: "damaged" },
    unreadable,
    control: null,
    control_damaged: false,
  };
}

describe("the run page of a damaged run", () => {
  it("says the record can't be read, with the run id and no Cancel", async () => {
    const run = await open("running", damaged());
    expect(run.node(key("unreadable"))?.textContent).toBe(
      "Relay can't read the saved state of this run.",
    );
    expect(run.node(key("run-id"))?.textContent).toBe("Run 0194f5a0-0000-7000-8000-000000000001");
    expect(run.node(key("advice"))?.textContent).toContain("can't cancel");
    expect(run.has(key("cancel-run"))).toBe(false);
    expect(run.has(key("pause"))).toBe(false);
    expect(run.notice()).toBeNull();
    run.dispose();
  });

  it("offers Cancel run alone for a manifest it can't read", async () => {
    const run = await open(
      "running",
      damaged({ part: "manifest", state: "running", cancel: true }),
    );
    expect(run.node(key("unreadable"))?.textContent).toBe(
      "Relay can't read the handoff saved for this run.",
    );
    expect(run.node(key("stored-state"))?.textContent).toBe("Stored state: running");
    expect(run.has(key("cancel-run"))).toBe(true);
    expect(run.has(key("pause"))).toBe(false);
    expect(run.has(key("advice"))).toBe(false);
    await run.press(key("cancel-run"));
    expect(run.has(key("cancel-confirm"))).toBe(true);
    run.dispose();
  });

  it("has neither buttons nor advice once the run has ended", async () => {
    const run = await open("running", damaged({ part: "manifest", state: "cancelled" }));
    expect(run.has(key("cancel-run"))).toBe(false);
    expect(run.has(key("advice"))).toBe(false);
    run.dispose();
  });
});

describe("a history the API refuses", () => {
  const refused = (): Promise<never> =>
    Promise.reject(new ApiError("conflict", 409, "cannot be read", "damaged_record"));

  it("is still an error on a run that reads", async () => {
    const run = await open("running", {}, refused);
    expect(run.has(key("state"))).toBe(false);
    expect(run.notice()).not.toBeNull();
    run.dispose();
  });

  it("is no error on a damaged run", async () => {
    const run = await open("running", damaged(), refused);
    expect(run.has(key("unreadable"))).toBe(true);
    expect(run.notice()).toBeNull();
    expect(run.banner()).toBeNull();
    run.dispose();
  });
});

describe("a damaged run whose records can't be read", () => {
  it("says why it can't be cancelled", async () => {
    const run = await open("running", damaged({ part: "records", state: "running" }));
    expect(run.node(key("unreadable"))?.textContent).toBe(
      "Relay can't read some of what is saved for this run.",
    );
    expect(run.node(key("advice"))?.textContent).toContain("this run's tasks and attempts");
    expect(run.has(key("cancel-run"))).toBe(false);
    run.dispose();
  });
});
