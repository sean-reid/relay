import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Api } from "../api/client.ts";
import type { Ctx } from "../ctx.ts";
import { FakeNode, stubDom } from "../testing/fake-dom.ts";
import { runsScreen } from "./runs.ts";

beforeEach(stubDom);
afterEach(() => {
  vi.unstubAllGlobals();
});

describe("an empty runs list", () => {
  it("says to type /handoff", async () => {
    const api = {
      runs: () => Promise.resolve({ items: [], next: null, damaged: [] }),
      storeControl: () => Promise.reject(new Error("none")),
      worker: () => Promise.reject(new Error("none")),
    } as unknown as Api;
    const ctx = {
      api,
      email: "owner@example.com",
      session: { signIn: () => Promise.resolve() },
      visibility: { hidden: () => false, subscribe: () => () => {} },
      timers: { setTimeout: () => 0, clearTimeout: () => {} },
      now: () => Date.parse("2026-11-27T10:00:00Z"),
    } as unknown as Ctx;
    const screen = runsScreen(ctx);
    for (let turn = 0; turn < 10; turn += 1) await new Promise((done) => setTimeout(done, 0));
    expect((screen.el as unknown as FakeNode).textContent).toContain(
      "Type /handoff in your coding agent",
    );
    screen.dispose();
  });
});
