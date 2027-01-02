import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Api } from "../api/client.ts";
import type { AttemptRecord, RunDetail, RunTask } from "../api/types.ts";
import type { Ctx } from "../ctx.ts";
import { TIER_NAME, VOCABULARY } from "../runs/words.ts";
import { FakeNode, stubDom } from "../testing/fake-dom.ts";
import { runDetailScreen } from "./run-detail.ts";

beforeEach(stubDom);
afterEach(() => {
  vi.unstubAllGlobals();
});

const ID = "0194f5a0-0000-7000-8000-000000000001";

function attempt(number: number, state: string, outcome: string, rung: number): AttemptRecord {
  return {
    attempt_id: `api-${number}`,
    number,
    state,
    rung,
    route_policy: rung ? "top-code@1" : "standard-code@1",
    failure_category: state === "rejected" ? "semantic" : null,
    detail: "",
    checks: [{ check_id: "builds", outcome, detail: "" }],
    evidence: {
      model: "sonnet",
      effort: "medium",
      turns: 8,
      requests: 7,
      input_tokens: 100,
      output_tokens: 10,
      ledger_usd: "0.4918",
    },
    bundle: { name: "b", size: 1, sha256: "0" },
  };
}

function task(id: string, state: string, attempts: AttemptRecord[] = []): RunTask {
  return {
    id,
    kind: "code",
    depends_on: id === "guide" ? ["api"] : [],
    environment: "shell@project",
    route_policy: "standard-code@1",
    model_budget_usd: "1.00",
    checks: ["builds"],
    change: true,
    record: { state, blocker: "" },
    attempts,
  };
}

const DETAIL: RunDetail = {
  run: {
    run_id: ID,
    project_id: "p",
    repository: "o/r",
    source_commit: "b".repeat(40),
    target_branch: "main",
    budget_total_usd: "14.00",
    state: "running",
    version: 4,
    submitted_at: "2026-11-27T09:00:00Z",
    updated_at: "2026-11-27T09:10:00Z",
    deadline_at: "2026-11-27T20:00:00Z",
  },
  tasks: [
    {
      ...task("api", "accepted", [
        attempt(1, "rejected", "failed", 0),
        attempt(2, "accepted", "passed", 1),
      ]),
    },
    task("cli", "pending"),
    {
      ...task("guide", "ready"),
      record: {
        state: "ready",
        blocker: "",
        carried: { run_id: ID, task_id: "guide", attempt_id: "guide-1" },
      },
    },
  ],
  candidate: {
    base_commit: "c".repeat(40),
    head: "d".repeat(40),
    integrated: [{ task_id: "api", attempt_id: "api-2" }],
    checks: [{ check_id: "builds", outcome: "passed", detail: "" }],
  },
  pull_request: null,
  publish_request: null,
  control: null,
  control_damaged: false,
  questions: [],
  escalation: {
    to: "top-code@1",
    task_budget_usd: "4.00",
    max_attempts: 2,
    pool_usd: "8.00",
    committed_usd: "1.75",
    free_usd: "6.25",
    over_committed: false,
    can_escalate: true,
  },
  estimate: null,
  carry: {
    from_run: ID,
    merge_untried: true,
    carried: [],
    reopened: [{ id: "cli", reason: "check builds changed" }],
  },
  carry_damaged: true,
  breaker: {
    ended: "finished",
    spent_usd: "0.31",
    spent_up_to: true,
    probes: [{ finding: "broke", reproduced: true, exit_status: 1, command: "c", detail: "d" }],
  },
  breaker_damaged: false,
  damaged: [],
  hints: [],
  live: [],
};

/** The text a reader sees with every Details section collapsed. */
function shown(node: FakeNode): string {
  if (node.tag === "details") {
    return node.children
      .filter((child) => child.tag === "summary")
      .map(shown)
      .join(" ");
  }
  return `${node.text} ${node.children.map(shown).join(" ")}`;
}

async function screen(detail: RunDetail): Promise<FakeNode> {
  const api = {
    run: () => Promise.resolve(detail),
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
  const view = runDetailScreen(ctx, ID);
  for (let turn = 0; turn < 10; turn += 1) await new Promise((resolve) => setTimeout(resolve, 0));
  view.dispose();
  return view.el as unknown as FakeNode;
}

describe("the run page's words", () => {
  it("keeps every internal term inside Details", async () => {
    const page = await screen(DETAIL);
    const text = shown(page);
    expect(text).toContain("Spent up to $1.29 of the $14.00 budget so far.");
    const found = Object.keys(VOCABULARY).filter((term) =>
      new RegExp(`\\b${term}\\b`, "i").test(text),
    );
    expect(found).toEqual([]);
    expect(text).not.toMatch(TIER_NAME);
    expect(text).not.toMatch(/\b[0-9a-f]{8}\b/);
    expect(page.textContent).toMatch(TIER_NAME);
    expect(page.textContent).toContain("latest commit dddddddd");
  });

  it("shows a running task's files and last call in two rows and folds the rest", async () => {
    const live = {
      task_id: "guide",
      attempt: 1,
      step: "working" as const,
      started_at: "2026-11-27T09:55:00Z",
      at: "2026-11-27T09:59:55Z",
      last_request_at: null,
      calling: true,
      spent_usd: "0.42",
      stale: false,
      diff: { files: 2, added: 3, removed: 1, paths: [{ path: "a.md", added: 3, removed: 1 }] },
      calls: [
        { kind: "run", text: "ran npm test" },
        { kind: "read", text: "read b.md" },
      ],
    };
    const running = task("guide", "running", [attempt(1, "running", "passed", 0)]);
    const page = await screen({ ...DETAIL, tasks: [running], live: [live] });
    expect(shown(page)).toContain("2 files changed, +3 −1");
    expect(shown(page)).toContain("ran npm test");
    expect(shown(page)).toContain("More");
    expect(shown(page)).not.toContain("read b.md");
    expect(page.textContent).toContain("a.md +3 −1");
    const older = await screen({
      ...DETAIL,
      tasks: [running],
      live: [{ ...live, diff: undefined, calls: undefined } as never],
    });
    expect(older.querySelector('[data-key="activity:guide"]')).toBeNull();
    expect(older.querySelector('[data-key="live:guide"]')).not.toBeNull();
  });

  it("says what a task starts after only until it has started", async () => {
    const running = { ...task("guide", "running"), depends_on: ["api"] };
    const page = await screen({ ...DETAIL, tasks: [running] });
    expect(shown(page)).not.toContain("Starts after");
    const waiting = await screen({ ...DETAIL, tasks: [task("guide", "pending")] });
    expect(shown(waiting)).toContain("Starts after api.");
  });

  it("uses none of the internal terms in the words it says instead", () => {
    const plain = Object.values(VOCABULARY).join(" . ");
    const found = Object.keys(VOCABULARY).filter((term) =>
      new RegExp(`\\b${term}\\b`, "i").test(plain),
    );
    expect(found).toEqual([]);
  });

  it("keeps a failed attempt's output and copy buttons outside Details", async () => {
    const page = await screen(DETAIL);
    const keys: string[] = [];
    const walk = (node: FakeNode): void => {
      if (node.tag === "details") return;
      const key = node.attributes["data-key"];
      if (key !== undefined) keys.push(key);
      node.children.forEach(walk);
    };
    walk(page);
    expect(keys).toContain("log:api:1:builds");
    expect(keys).toContain("copy:api:1");
    expect(keys).not.toContain("copy:api:2");
  });
});
