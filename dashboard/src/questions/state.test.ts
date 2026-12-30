import { describe, expect, it } from "vitest";
import { ApiError } from "../api/client.ts";
import {
  CANCEL_RUN,
  LEGACY_DROP,
  STOP,
  cancelsRun,
  typedAnswer,
  MAX_ANSWER,
  NEAR_LIMIT,
  announcement,
  answerLength,
  badgeLabel,
  badgeSpeech,
  canSend,
  countLine,
  damagedLine,
  defaultLine,
  dropsTask,
  kindLabel,
  movedLine,
  movedReason,
  questionAnchor,
  questionKey,
  Sequence,
  sentLine,
  step,
  verdict,
  waitingLine,
  type CardState,
} from "./state.ts";

// U+10400 takes two UTF-16 units and one code point.
const ASTRAL = String.fromCodePoint(0x10400);
const OPEN: CardState = { kind: "open" };
const SENDING: CardState = { kind: "sending" };
const conflict = (code: string): ApiError => new ApiError("conflict", 409, "moved", code);

describe("the answer text", () => {
  it("counts characters the way the API does", () => {
    expect(answerLength("")).toBe(0);
    expect(answerLength("abc")).toBe(3);
    expect(answerLength(ASTRAL.repeat(3))).toBe(3);
    expect(ASTRAL.repeat(3).length).toBe(6);
  });

  it("allows 1 to 2000 characters and refuses a blank answer", () => {
    expect(verdict("")).toBe("empty");
    expect(verdict("  \n\t ")).toBe("empty");
    expect(verdict("a")).toBe("ok");
    expect(verdict("x".repeat(MAX_ANSWER))).toBe("ok");
    expect(verdict("x".repeat(MAX_ANSWER + 1))).toBe("long");
    expect(verdict(ASTRAL.repeat(MAX_ANSWER))).toBe("ok");
    expect(canSend("x")).toBe(true);
    expect(canSend("")).toBe(false);
    expect(canSend("x".repeat(MAX_ANSWER + 1))).toBe(false);
  });

  it("shows a count only near the limit, and says how far over", () => {
    expect(countLine("x".repeat(NEAR_LIMIT - 1))).toBeNull();
    expect(countLine("x".repeat(NEAR_LIMIT))).toBe("1,800 of 2,000");
    expect(countLine("x".repeat(MAX_ANSWER))).toBe("2,000 of 2,000");
    expect(countLine("x".repeat(MAX_ANSWER + 13))).toBe("2,013 of 2,000, 13 too many");
  });
});

describe("the drop warning", () => {
  it("applies to the stop choice on any question and to the old label on the controller's", () => {
    for (const asked_by of ["controller", "worker"] as const) {
      expect(dropsTask({ asked_by }, STOP)).toBe(true);
    }
    expect(dropsTask({ asked_by: "controller" }, LEGACY_DROP)).toBe(true);
    expect(dropsTask({ asked_by: "worker" }, LEGACY_DROP)).toBe(false);
  });

  it("needs the exact label", () => {
    for (const near of ["stop this task", `${STOP} `, ` ${STOP}`, STOP.toUpperCase(), "Stop"]) {
      for (const asked_by of ["controller", "worker"] as const) {
        expect(dropsTask({ asked_by }, near), near).toBe(false);
      }
    }
    expect(dropsTask({ asked_by: "controller" }, LEGACY_DROP.toLowerCase())).toBe(false);
  });
});

describe("a typed stop", () => {
  it("is sent as the exact label when it differs only in case and surrounding whitespace", () => {
    for (const typed of ["stop this task", " STOP THIS TASK\n", "\u00a0Stop this task"]) {
      expect(typedAnswer(typed), typed).toBe(STOP);
    }
  });

  it("leaves any other text as typed", () => {
    for (const typed of ["please stop this task", "stop this task.", "Drop the task", "  hello "]) {
      expect(typedAnswer(typed), typed).toBe(typed);
    }
  });
});

describe("the tab badge", () => {
  it("shows nothing for none or unknown, the count to nine, and 9+ beyond", () => {
    expect(badgeLabel(null)).toBeNull();
    expect(badgeLabel(0)).toBeNull();
    expect(badgeLabel(1)).toBe("1");
    expect(badgeLabel(9)).toBe("9");
    expect(badgeLabel(10)).toBe("9+");
    expect(badgeLabel(250)).toBe("9+");
    expect(badgeSpeech(null)).toBe("");
    expect(badgeSpeech(3)).toBe(", 3 waiting");
    expect(badgeSpeech(12)).toBe(", more than nine waiting");
  });

  it("says how many are waiting in words", () => {
    expect(waitingLine(1)).toBe("1 question waiting");
    expect(waitingLine(4)).toBe("4 questions waiting");
  });
});

describe("labels and keys", () => {
  it("puts every kind in words, and an unknown kind as a plain question", () => {
    expect(kindLabel("stuck")).toBe("Task is stuck");
    expect(kindLabel("conflict")).toBe("Conflicting instructions");
    expect(kindLabel("from-the-future")).toBe("Question");
  });

  it("keys a question by run and id, since ids repeat across runs", () => {
    const one = { run_id: "r1", question_id: "api-1-1" };
    const two = { run_id: "r2", question_id: "api-1-1" };
    expect(questionKey(one)).not.toBe(questionKey(two));
    expect(questionAnchor(one)).toBe("question-r1-api-1-1");
  });

  it("names the runs of questions that could not be read", () => {
    expect(damagedLine([])).toBeNull();
    const id = (n: number): string => `0194f5a${n}-0000-7000-8000-000000000001`;
    expect(damagedLine([{ run_id: id(1), question_id: "a-1-1" }])).toBe(
      "1 question could not be read, on run 0194f5a1.",
    );
    expect(
      damagedLine([
        { run_id: id(1), question_id: "a-1-1" },
        { run_id: id(1), question_id: "a-1-2" },
        { run_id: id(2), question_id: "b-1-1" },
      ]),
    ).toBe("3 questions could not be read, on runs 0194f5a1, 0194f5a2.");
    expect(damagedLine([1, 2, 3, 4, 5].map((n) => ({ run_id: id(n), question_id: "q-1-1" })))).toBe(
      "5 questions could not be read, on runs 0194f5a1, 0194f5a2, 0194f5a3 and 2 more.",
    );
  });
});

describe("the card state table", () => {
  it("goes from open to sending to sent", () => {
    const sending = step(OPEN, { type: "send" });
    expect(sending).toEqual(SENDING);
    expect(step(sending, { type: "sent", drops: true })).toEqual({ kind: "sent", drops: true });
  });

  it("ignores a second send while sending, so a double click sends once", () => {
    expect(step(SENDING, { type: "send" })).toBe(SENDING);
  });

  it("fails back to something the owner can retry, and retrying sends again", () => {
    const error = new Error("down");
    const failed = step(SENDING, { type: "failed", error });
    expect(failed).toEqual({ kind: "failed", error });
    expect(step(failed, { type: "send" })).toEqual(SENDING);
  });

  it("goes back to open when the question moved, so the list can reload", () => {
    expect(step(SENDING, { type: "moved", reason: "answered" })).toEqual(OPEN);
  });

  it("keeps a sent card sent whatever comes after", () => {
    const sent: CardState = { kind: "sent", drops: false };
    for (const event of [
      { type: "send" },
      { type: "moved", reason: "answered" },
      { type: "failed", error: new Error("late") },
      { type: "sent", drops: true },
    ] as const) {
      expect(step(sent, event)).toBe(sent);
    }
  });

  it("does nothing for events that do not apply to a state", () => {
    expect(step(OPEN, { type: "sent", drops: false })).toBe(OPEN);
    expect(step(OPEN, { type: "moved", reason: "answered" })).toBe(OPEN);
  });
});

describe("moved conflicts", () => {
  it("name why the question is no longer as the page read it", () => {
    expect(movedReason(conflict("already_answered"))).toBe("answered");
    expect(movedReason(conflict("stale_version"))).toBe("changed");
    expect(movedReason(conflict("damaged_question"))).toBe("damaged");
    expect(movedReason(conflict("something_else"))).toBeNull();
    expect(movedReason(new ApiError("server", 503, "down", "store_unavailable"))).toBeNull();
    expect(movedReason(new Error("x"))).toBeNull();
  });

  it("say each reason in its own words, and claim a reload only when there was one", () => {
    expect(movedLine("answered", true)).toBe(
      "That question was already answered. The list was reloaded.",
    );
    expect(movedLine("changed", true)).toBe("That question changed. The list was reloaded.");
    expect(movedLine("damaged", true)).toBe(
      "That question could not be read, so it cannot be answered here. The list was reloaded.",
    );
    expect(movedLine("changed", false)).toBe(
      "That question changed. The list could not be reloaded yet.",
    );
  });
});

describe("the order of list responses", () => {
  it("drops a response that began before a newer one was applied", () => {
    const order = new Sequence();
    const slow = order.begin();
    const fast = order.begin();
    expect(order.accept(fast)).toBe(true);
    expect(order.stale(slow)).toBe(true);
    expect(order.accept(slow)).toBe(false);
  });

  it("applies responses that arrive in the order they began", () => {
    const order = new Sequence();
    const first = order.begin();
    const second = order.begin();
    expect(order.accept(first)).toBe(true);
    expect(order.accept(second)).toBe(true);
  });

  it("knows when a newer response is on screen, and not after a fence alone", () => {
    const order = new Sequence();
    const slow = order.begin();
    order.accept(order.begin());
    expect(order.overtaken(slow)).toBe(true);
    const fenced = new Sequence();
    const early = fenced.begin();
    fenced.fence();
    expect(fenced.overtaken(early)).toBe(false);
  });

  it("fences off every response that began before an answer returned, and keeps later ones", () => {
    const order = new Sequence();
    const before = order.begin();
    order.fence();
    const after = order.begin();
    expect(order.accept(before)).toBe(false);
    expect(order.accept(after)).toBe(true);
  });
});

describe("the announcements", () => {
  it("says nothing when the state did not change", () => {
    expect(announcement(OPEN, OPEN)).toBeNull();
    expect(announcement(SENDING, SENDING)).toBeNull();
  });

  it("announces sending, the recorded answer, and a failure", () => {
    expect(announcement(OPEN, SENDING)).toBe("Sending your answer.");
    expect(announcement(SENDING, { kind: "sent", drops: false })).toBe(
      "Answer recorded. The run continues when the controller next works it.",
    );
    expect(announcement(SENDING, { kind: "sent", drops: true })).toBe(
      "Answer recorded. The task will be failed when the run is next worked.",
    );
    expect(announcement(SENDING, { kind: "failed", error: new Error("It is down.") })).toBe(
      "The answer was not sent. It is down.",
    );
  });

  it("leaves a moved question to the screen, which knows whether the list reloaded", () => {
    expect(announcement(SENDING, OPEN)).toBeNull();
    expect(announcement({ kind: "failed", error: null }, OPEN)).toBeNull();
  });

  it("uses the same sentence for the card as for the announcement", () => {
    expect(sentLine(false)).toBe(
      "Answer recorded. The run continues when the controller next works it.",
    );
    expect(sentLine(true)).toContain("will be failed");
  });
});

describe("the default line", () => {
  it("names the choice and the time it is taken", () => {
    const line = defaultLine("Use B", "2026-11-27T18:30:00Z", Date.parse("2026-11-27T10:00:00Z"));
    expect(line).toMatch(/^If unanswered, "Use B" is taken at \d{2}:\d{2}\.$/);
  });
});

describe("an answer that cancels the run", () => {
  const offered = { asked_by: "controller", choices: ["Try again", CANCEL_RUN, STOP] } as const;
  const asked = { ...offered, choices: [...offered.choices] };

  it("is the cancel choice in any case, or the stop choice", () => {
    expect(cancelsRun(asked, CANCEL_RUN)).toBe(true);
    expect(cancelsRun(asked, " cancel THE run ")).toBe(true);
    expect(cancelsRun(asked, STOP)).toBe(true);
    expect(cancelsRun(asked, LEGACY_DROP)).toBe(true);
    expect(cancelsRun(asked, "Try again")).toBe(false);
  });

  it("is never one on a worker's question or one that does not offer it", () => {
    expect(cancelsRun({ ...asked, asked_by: "worker" }, CANCEL_RUN)).toBe(false);
    expect(cancelsRun({ ...asked, choices: ["Try again", STOP] }, CANCEL_RUN)).toBe(false);
  });

  it("is said on the sent card", () => {
    expect(sentLine(true, true)).toContain("run will be cancelled");
    expect(step({ kind: "sending" }, { type: "sent", drops: false, cancels: true })).toEqual({
      kind: "sent",
      drops: false,
      cancels: true,
    });
  });
});
