import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { WaitingQuestion } from "../api/types.ts";
import { FakeNode, stubDom } from "../testing/fake-dom.ts";
import { questionCard } from "./question-card.ts";

beforeEach(stubDom);
afterEach(() => {
  vi.unstubAllGlobals();
});

function waiting(kind: string): WaitingQuestion {
  return {
    run: { run_id: "r1", project_id: "demo", state: "needs_input" },
    question: {
      question_id: "api-2-1",
      run_id: "r1",
      task_id: "api",
      attempt_id: "api-2",
      kind,
      text: "Try again, or stop?",
      choices: ["Try again", "Stop this task"],
      asked_by: "controller",
      asked_at: "2026-11-27T10:00:00Z",
      state: "pending",
      answer: null,
      answered_by: null,
      answered_at: null,
      version: 0,
    },
  };
}

function heldBlock(card: { el: unknown; key: string }): FakeNode {
  const found = (card.el as FakeNode).querySelector(`[data-key="held:${card.key}"]`);
  if (found === null) throw new Error("the card has no held-out block");
  return found;
}

const hooks = { send: () => undefined, signIn: () => undefined };

describe("a stuck question's held-out lines", () => {
  it("renders the lines as text, never as markup", async () => {
    const lines = ["case-1: expected 1", "<b>case-2</b>"];
    const card = questionCard(waiting("stuck"), 0, {
      ...hooks,
      held: () => Promise.resolve({ unit: lines }),
    });
    await Promise.resolve();
    const held = heldBlock(card);
    expect(held.hidden).toBe(false);
    expect(held.textContent).toContain("Held-out check unit");
    expect(held.textContent).toContain(lines.join("\n"));
    expect(held.find((node) => node.tag === "b")).toBeNull();
  });

  it("stays hidden when there are none or the request fails", async () => {
    const empty = questionCard(waiting("stuck"), 0, { ...hooks, held: () => Promise.resolve({}) });
    const failed = questionCard(waiting("stuck"), 0, {
      ...hooks,
      held: () => Promise.reject(new Error("no")),
    });
    await Promise.resolve();
    expect(heldBlock(empty).hidden).toBe(true);
    expect(heldBlock(failed).hidden).toBe(true);
  });

  it("is not asked for a question that is not stuck", () => {
    const held = vi.fn(() => Promise.resolve({}));
    questionCard(waiting("conflict"), 0, { ...hooks, held });
    expect(held).not.toHaveBeenCalled();
  });
});
