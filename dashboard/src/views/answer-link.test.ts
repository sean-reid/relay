import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AnswerLinkApi, Answerer } from "../api/answer-link.ts";
import { FakeNode, stubDom } from "../testing/fake-dom.ts";
import { mountAnswerLink } from "./answer-link.ts";

beforeEach(stubDom);
afterEach(() => {
  vi.unstubAllGlobals();
});

async function closedBy(by: Answerer): Promise<string> {
  const question = {
    task_id: "api",
    kind: "conflict",
    text: "Which wins?",
    choices: ["Use A", "Use B"],
    answered: { answer: "Use B", by },
  };
  const api = { show: () => Promise.resolve({ question }) } as unknown as AnswerLinkApi;
  const root = new FakeNode("div");
  mountAnswerLink(root as unknown as HTMLElement, api, "t");
  await vi.waitFor(() => {
    expect(root.textContent).toContain("Use B");
  });
  return root.textContent;
}

describe("an option link to a closed question", () => {
  it("says the default was taken only when it was", async () => {
    expect(await closedBy("default")).toContain("so the default was taken");
    expect(await closedBy("owner")).not.toContain("default");
  });

  it("does not say the owner answered a question relay closed", async () => {
    const shown = await closedBy("relay");
    expect(shown).toContain("Relay closed the question to api:");
    expect(shown).not.toContain("Already answered");
  });
});
