import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AttemptRecord } from "../api/types.ts";
import { FakeNode, stubDom } from "../testing/fake-dom.ts";
import { copyOpenButton, openCommand } from "./attempt-copy.ts";

const RUN = "0194f5a0-0000-7000-8000-000000000001";
const BUNDLE = { name: "attempts/api-1.bundle", size: 120, sha256: "a".repeat(64) };

function attempt(number: number, bundle?: AttemptRecord["bundle"]): AttemptRecord {
  return {
    attempt_id: `api-${number}`,
    number,
    state: "rejected",
    failure_category: "semantic",
    detail: "",
    checks: [],
    ...(bundle === undefined ? {} : { bundle }),
  };
}

beforeEach(() => {
  stubDom();
  vi.useFakeTimers();
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("openCommand", () => {
  it("names the run, the task and the attempt number", () => {
    expect(openCommand(RUN, "api", attempt(2, BUNDLE))).toBe(`agentctl attempt open ${RUN} api 2`);
  });

  it("quotes a word the shell would split", () => {
    expect(openCommand(RUN, "it's here", attempt(1, BUNDLE))).toBe(
      `agentctl attempt open ${RUN} 'it'\\''s here' 1`,
    );
  });
});

describe("copyOpenButton", () => {
  it("is absent for an attempt that kept no bundle", () => {
    expect(copyOpenButton(RUN, "api", attempt(1))).toBeNull();
  });

  it("copies the command and says so for two seconds", async () => {
    const written: string[] = [];
    vi.stubGlobal("navigator", {
      clipboard: {
        writeText: (text: string) => {
          written.push(text);
          return Promise.resolve();
        },
      },
    });
    const item = copyOpenButton(RUN, "api", attempt(1, BUNDLE)) as unknown as FakeNode;
    const button = item.children[0] as FakeNode;
    expect(button.textContent).toBe("Copy command");
    expect(button.getAttribute("aria-label")).toBe("Copy the command that opens attempt 1 of api");

    button.click();
    await vi.advanceTimersByTimeAsync(0);
    expect(written).toEqual([`agentctl attempt open ${RUN} api 1`]);
    expect(button.textContent).toBe("Copied");
    expect(item.children[1]?.textContent).toBe("Copied");

    const again = copyOpenButton(RUN, "api", attempt(1, BUNDLE)) as unknown as FakeNode;
    expect(again.children[0]?.textContent).toBe("Copied");

    await vi.advanceTimersByTimeAsync(2000);
    expect(button.textContent).toBe("Copy command");
    expect(item.children[1]?.textContent).toBe("");
  });

  it("says when the clipboard refuses, then goes back", async () => {
    vi.stubGlobal("navigator", {});
    const item = copyOpenButton(RUN, "api", attempt(3, BUNDLE)) as unknown as FakeNode;
    const button = item.children[0] as FakeNode;
    button.click();
    await vi.advanceTimersByTimeAsync(0);
    expect(button.textContent).toBe("Could not copy");
    await vi.advanceTimersByTimeAsync(2000);
    expect(button.textContent).toBe("Copy command");
    expect(item.children[1]?.textContent).toBe("");
  });

  it("keeps each button's own confirmation when another is copied inside two seconds", async () => {
    vi.stubGlobal("navigator", { clipboard: { writeText: () => Promise.resolve() } });
    const other = "0194f5a0-0000-7000-8000-0000000000bb";
    const first = copyOpenButton(RUN, "api", attempt(1, BUNDLE)) as unknown as FakeNode;
    const second = copyOpenButton(other, "api", attempt(1, BUNDLE)) as unknown as FakeNode;
    const one = first.children[0] as FakeNode;
    const two = second.children[0] as FakeNode;

    one.click();
    await vi.advanceTimersByTimeAsync(1500);
    two.click();
    await vi.advanceTimersByTimeAsync(0);
    expect(one.textContent).toBe("Copied");
    expect(two.textContent).toBe("Copied");

    await vi.advanceTimersByTimeAsync(600);
    expect(one.textContent).toBe("Copy command");
    expect(two.textContent).toBe("Copied");

    await vi.advanceTimersByTimeAsync(1500);
    expect(two.textContent).toBe("Copy command");
  });

  it("restarts the two seconds when the same button is clicked again", async () => {
    vi.stubGlobal("navigator", { clipboard: { writeText: () => Promise.resolve() } });
    const item = copyOpenButton(RUN, "api", attempt(1, BUNDLE)) as unknown as FakeNode;
    const button = item.children[0] as FakeNode;

    button.click();
    await vi.advanceTimersByTimeAsync(1500);
    button.click();
    await vi.advanceTimersByTimeAsync(1000);
    expect(button.textContent).toBe("Copied");

    await vi.advanceTimersByTimeAsync(1100);
    expect(button.textContent).toBe("Copy command");
  });
});
