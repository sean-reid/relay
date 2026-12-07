import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { publishPanel, type PublishPanel } from "./publish-panel.ts";

class FakeNode {
  children: FakeNode[] = [];
  attributes: Record<string, string> = {};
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
  addEventListener(): void {}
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

function panel(view: PublishPanel["view"]): PublishPanel {
  const nothing = (): void => {};
  return {
    view,
    repository: "OWNER/REPO",
    branch: "relay/run-0194f5a0",
    now: Date.parse("2026-11-27T10:00:00Z"),
    confirming: false,
    sending: false,
    ask: nothing,
    confirm: nothing,
    cancel: nothing,
    retry: nothing,
  };
}

describe("publishPanel", () => {
  it("shows the problem of a pull request left on a run that ended, and no button", () => {
    const problem =
      "A pull request is open at https://github.com/OWNER/REPO/pull/7, but the run was cancelled before that was recorded; close it";
    const shown = publishPanel(panel({ kind: "opened", problem })) as unknown as FakeNode[];
    expect(shown).toHaveLength(1);
    expect(shown[0]?.tag).toBe("p");
    expect(shown[0]?.attributes["data-key"]).toBe("publish-problem");
    expect(shown[0]?.content).toBe(problem);
  });
});
