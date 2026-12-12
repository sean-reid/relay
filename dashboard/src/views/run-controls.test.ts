import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, type Api } from "../api/client.ts";
import type { RunDetail } from "../api/types.ts";
import { runControls, type RunControls, type RunControlsDeps } from "./run-controls.ts";

class FakeNode {
  children: FakeNode[] = [];
  attributes: Record<string, string> = {};
  tabIndex = 0;
  dataset: Record<string, string> = {};
  tag: string;
  text: string;
  constructor(tag: string, text = "") {
    this.tag = tag;
    this.text = text;
  }
  appendChild(child: FakeNode): FakeNode {
    this.children.push(child);
    return child;
  }
  setAttribute(name: string, value: string): void {
    this.attributes[name] = value;
  }
  getAttribute(name: string): string | null {
    return this.attributes[name] ?? null;
  }
  listeners: Record<string, () => void> = {};
  addEventListener(name: string, listener: () => void): void {
    this.listeners[name] = listener;
  }
  find(key: string): FakeNode | null {
    if (this.attributes["data-key"] === key) return this;
    for (const child of this.children) {
      const found = child.find(key);
      if (found !== null) return found;
    }
    return null;
  }
  get content(): string {
    return this.text + this.children.map((child) => child.content).join("");
  }
}

beforeEach(() => {
  vi.stubGlobal("Node", FakeNode);
  vi.stubGlobal("document", {
    createElement: (tag: string) => new FakeNode(tag),
    createTextNode: (text: string) => new FakeNode("#text", text),
  });
});

afterEach(() => {
  vi.unstubAllGlobals();
});

const NOW = Date.parse("2026-11-27T10:00:00Z");

function detail(state: "running" | "failed"): RunDetail {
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
      updated_at: "2026-11-27T09:10:00Z",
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
    damaged: [],
  };
}

function setup(pause: () => Promise<never>): {
  render: (shown?: RunDetail) => { section: FakeNode[]; notice: FakeNode | null };
  press: (key: string) => Promise<void>;
} {
  const held = detail("running");
  const api = { pauseRun: pause } as unknown as Api;
  let latest: ReturnType<RunControls["render"]>["section"] = [];
  const deps: RunControlsDeps = {
    api,
    id: "run",
    signal: new AbortController().signal,
    detail: () => held,
    apply: () => {},
    fence: () => {},
    reload: async () => {},
    render: () => {},
    focus: () => {},
    say: () => {},
    signIn: () => {},
  };
  const controls = runControls(deps);
  const render = (shown = held) => {
    const out = controls.render(shown, NOW);
    latest = out.section;
    return {
      section: out.section as unknown as FakeNode[],
      notice: out.notice as unknown as FakeNode | null,
    };
  };
  return {
    render,
    press: async (key) => {
      for (const node of latest as unknown as FakeNode[]) node.find(key)?.listeners["click"]?.();
      await new Promise((resolve) => setTimeout(resolve, 0));
    },
  };
}

const refuse = (): Promise<never> => Promise.reject(new ApiError("network", 0, "offline"));

describe("runControls", () => {
  it("keeps a failed request's notice across renders", async () => {
    const run = setup(refuse);
    run.render();
    await run.press("pause");
    expect(run.render().notice?.content).toContain("Cannot reach the API");
    expect(run.render().notice).not.toBeNull();
    expect(run.render().notice).not.toBeNull();
  });

  it("drops the notice when the view changes", async () => {
    const run = setup(refuse);
    run.render();
    await run.press("pause");
    expect(run.render().notice).not.toBeNull();
    expect(run.render(detail("failed")).notice).toBeNull();
  });

  it("drops the notice when another request starts", async () => {
    let calls = 0;
    const run = setup(() => {
      calls += 1;
      return calls === 1 ? refuse() : new Promise<never>(() => {});
    });
    run.render();
    await run.press("pause");
    expect(run.render().notice).not.toBeNull();
    await run.press("pause");
    expect(run.render().notice).toBeNull();
  });
});
