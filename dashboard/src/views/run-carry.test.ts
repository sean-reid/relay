import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Api } from "../api/client.ts";
import type { RunDetail, RunTask } from "../api/types.ts";
import type { Ctx } from "../ctx.ts";
import { FakeNode, stubDom } from "../testing/fake-dom.ts";
import { runDetailScreen } from "./run-detail.ts";

beforeEach(stubDom);
afterEach(() => {
  vi.unstubAllGlobals();
});

const ID = "0194f5a0-0000-7000-8000-000000000001";
const EARLIER = "0194f5a0-0000-7000-8000-0000000000aa";

function task(id: string, state: string, record: Record<string, unknown> = {}): RunTask {
  return {
    id,
    kind: "code",
    depends_on: [],
    environment: "shell@project",
    route_policy: "standard-code@1",
    model_budget_usd: "1.00",
    checks: [],
    record: { state, blocker: "", ...record },
    attempts: [],
  };
}

function detail(tasks: RunTask[], carry: RunDetail["carry"], damaged = false): RunDetail {
  return {
    run: {
      run_id: ID,
      project_id: "p",
      repository: "o/r",
      source_commit: "a".repeat(40),
      target_branch: "main",
      budget_total_usd: "6.00",
      state: "running",
      version: 4,
      submitted_at: "2026-11-27T09:00:00Z",
      updated_at: "2026-11-27T09:10:00Z",
      deadline_at: "2026-11-27T20:00:00Z",
    },
    tasks,
    candidate: null,
    pull_request: null,
    publish_request: null,
    control: null,
    control_damaged: false,
    questions: [],
    escalation: null,
    estimate: null,
    carry,
    carry_damaged: damaged,
    breaker: null,
    breaker_damaged: false,
    damaged: [],
    hints: [],
    live: [],
  };
}

async function shown(found: RunDetail): Promise<FakeNode> {
  const api = {
    run: () => Promise.resolve(found),
    storeControl: () => Promise.reject(new Error("none")),
    events: () => Promise.resolve({ items: [], next: null }),
  } as unknown as Api;
  const ctx = {
    api,
    session: { signIn: () => Promise.resolve() },
    visibility: { hidden: () => false, subscribe: () => () => {} },
    timers: { setTimeout: () => 0, clearTimeout: () => {} },
    now: () => Date.parse("2026-11-27T10:00:00Z"),
  } as unknown as Ctx;
  const screen = runDetailScreen(ctx, ID);
  for (let turn = 0; turn < 10; turn += 1) await new Promise((resolve) => setTimeout(resolve, 0));
  screen.dispose();
  return screen.el as unknown as FakeNode;
}

const CARRY = {
  from_run: EARLIER,
  merge_untried: true,
  carried: [
    { id: "api", from_run: EARLIER, from_task: "api", attempt: "api-1", spent_usd: "0.0125" },
  ],
  reopened: [{ id: "guide", reason: "check guide-covers-api changed" }],
};

describe("a run that carries tasks", () => {
  it("marks a carried task with its source and old spend, and a reopened one with its reason", async () => {
    const screen = await shown(
      detail(
        [
          task("api", "accepted", {
            carried: { run_id: EARLIER, task_id: "api", attempt_id: "api-1" },
          }),
          task("guide", "ready"),
        ],
        CARRY,
      ),
    );
    const text = screen.textContent;
    expect(text).toContain("reused");
    expect(text).toContain("Reused from run 0194f5a0, attempt api-1");
    expect(text).toContain("$0.01 was spent there, not counted here.");
    expect(text).toContain("run again");
    expect(text).toContain("Run again: check guide-covers-api changed");
    expect(text).toContain("It is tried when the run starts");
  });

  it("says so in a banner when the carry record could not be read", async () => {
    const screen = await shown(detail([task("api", "accepted")], null, true));
    expect(screen.textContent).toContain("reused from an earlier run could not be read");
  });

  it("says nothing of carrying for a run without the block", async () => {
    const text = (await shown(detail([task("api", "accepted")], null))).textContent;
    expect(text).not.toContain("Reused");
    expect(text).not.toContain("Run again");
    expect(text).not.toContain("tried when the run starts");
  });
});

describe("a task that split", () => {
  const plan = { summary: "two files and a join", tasks: ["api-reach", "api-join"] };

  it("reads splitting, shows the plan and nests the sub-tasks, marking the one that joined", async () => {
    const parent = { ...task("api", "accepted", { joined_by: "api-join" }), plan };
    const screen = await shown(
      detail([parent, task("api-reach", "accepted"), task("api-join", "accepted")], null),
    );
    const text = screen.textContent;
    expect(text).toContain("Split into 2 tasks: two files and a join");
    expect(text).toContain("Joined by api-join.");
    expect(text).toContain("Its commit is what api was accepted with.");
    const nested = screen.find((node) => node.className === "subs")?.textContent ?? "";
    expect(nested.indexOf("api-reach")).toBeGreaterThanOrEqual(0);
    expect(nested.indexOf("api-reach")).toBeLessThan(nested.indexOf("api-join"));
    expect(nested).toContain("joined");
  });

  it("reads splitting until the join is accepted", async () => {
    const parent = { ...task("api", "splitting"), plan };
    const text = (
      await shown(detail([parent, task("api-reach", "running"), task("api-join", "pending")], null))
    ).textContent;
    expect(text).toContain("splitting");
    expect(text).not.toContain("Joined by");
  });
});
