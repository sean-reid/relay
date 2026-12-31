import { describe, expect, it } from "vitest";
import { ApiError } from "../api/client.ts";
import type { RunControl, RunDetail, RunState, StoreControl, Wanted } from "../api/types.ts";
import {
  controlAnnouncement,
  controlMoved,
  controlView,
  heldLine,
  holdLine,
  monthLine,
  monthName,
  storeAnnouncement,
  storeView,
  type ControlView,
} from "./state.ts";

const ASKED = "2026-11-27T09:20:00Z";
const IN_NOVEMBER = Date.parse("2026-11-20T00:00:00Z");

function control(wanted: Wanted, pending: boolean): RunControl {
  return {
    run_id: "0194f5a0-0000-7000-8000-000000000001",
    wanted,
    requested_by: { kind: "owner", id: "o" },
    requested_at: ASKED,
    version: 0,
    pending,
  };
}

function detail(state: RunState, asked: RunControl | null = null, damaged = false): RunDetail {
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
    control: asked,
    control_damaged: damaged,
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

describe("controlView", () => {
  it.each([
    "draft",
    "preflight",
    "ready",
    "queued",
    "running",
    "verifying",
    "publishing",
    "needs_input",
  ] as const)("a %s run with no request offers Pause and Cancel run", (state) => {
    expect(controlView(detail(state))).toEqual({ kind: "live" });
  });

  it("a pause waiting for the controller says so, and says the attempt finishes first only while running", () => {
    const asked = control("paused", true);
    expect(controlView(detail("running", asked))).toEqual({
      kind: "pause-asked",
      requestedAt: ASKED,
      running: true,
    });
    for (const state of ["ready", "queued", "verifying", "publishing", "needs_input"] as const) {
      expect(controlView(detail(state, asked))).toEqual({
        kind: "pause-asked",
        requestedAt: ASKED,
        running: false,
      });
    }
  });

  it("a paused run offers Resume, whether it holds no request or the pause that was applied", () => {
    expect(controlView(detail("paused"))).toEqual({ kind: "paused" });
    expect(controlView(detail("paused", control("paused", false)))).toEqual({ kind: "paused" });
  });

  it("a resume waiting for the controller says so", () => {
    expect(controlView(detail("paused", control("running", true)))).toEqual({
      kind: "resume-asked",
      requestedAt: ASKED,
    });
  });

  it("a resume that was applied is a live run again", () => {
    expect(controlView(detail("queued", control("running", false)))).toEqual({ kind: "live" });
  });

  it.each(["running", "paused", "publishing"] as const)(
    "a cancel waiting for the controller shows no buttons on a %s run",
    (state) => {
      expect(controlView(detail(state, control("cancelled", true)))).toEqual({
        kind: "cancel-asked",
        requestedAt: ASKED,
      });
    },
  );

  it.each(["merged", "completed_with_pr", "incomplete", "failed", "cancelled"] as const)(
    "a %s run offers nothing",
    (state) => {
      expect(controlView(detail(state))).toEqual({ kind: "none" });
      expect(controlView(detail(state, control("cancelled", false), true))).toEqual({
        kind: "none",
      });
    },
  );

  it("a control that cannot be read shows the damaged line over any request", () => {
    expect(controlView(detail("running", null, true))).toEqual({ kind: "damaged" });
    expect(controlView(detail("paused", control("running", true), true))).toEqual({
      kind: "damaged",
    });
  });
});

describe("controlAnnouncement", () => {
  const live: ControlView = { kind: "live" };
  const pauseAsked: ControlView = { kind: "pause-asked", requestedAt: ASKED, running: true };
  const resumeAsked: ControlView = { kind: "resume-asked", requestedAt: ASKED };
  const cancelAsked: ControlView = { kind: "cancel-asked", requestedAt: ASKED };
  const paused: ControlView = { kind: "paused" };
  const none: ControlView = { kind: "none" };

  it.each([
    ["a pause is asked", live, pauseAsked, "running", "Pause requested."],
    ["a resume is asked", paused, resumeAsked, "paused", "Resume requested."],
    ["a cancel is asked", live, cancelAsked, "running", "Cancel requested."],
    ["the controller pauses the run", pauseAsked, paused, "paused", "The run is paused."],
    ["the controller resumes the run", resumeAsked, live, "queued", "The run resumed."],
    ["a pause still waiting is taken back", pauseAsked, live, "running", "Resume requested."],
    ["the controller cancels the run", cancelAsked, none, "cancelled", "The run is cancelled."],
  ])("says so when %s", (_name, before, after, state, words) => {
    expect(controlAnnouncement(before, after, state)).toBe(words);
  });

  it.each([
    ["the page has just opened", null, live, "running"],
    ["nothing changed", live, live, "running"],
    ["a run is paused by someone else", live, paused, "paused"],
    ["a run is resumed by someone else", paused, live, "queued"],
    ["a cancel ends in a run that failed first", cancelAsked, none, "failed"],
    ["a pause ends with the run finished", pauseAsked, none, "merged"],
    ["a run turns damaged", live, { kind: "damaged" } as const, "running"],
  ])("stays quiet when %s", (_name, before, after, state) => {
    expect(controlAnnouncement(before, after, state)).toBeNull();
  });
});

describe("controlMoved", () => {
  const conflict = (code: string | null) => new ApiError("conflict", 409, "x", code);

  it.each(["run_finished", "cancelling", "not_paused"])(
    "treats %s as the run having moved",
    (code) => {
      expect(controlMoved(conflict(code))).toBe(true);
    },
  );

  it.each(["clock", "damaged_control", "damaged_records", "stale_version", null])(
    "shows %s as an error",
    (code) => {
      expect(controlMoved(conflict(code))).toBe(false);
    },
  );

  it("never treats another kind of failure as the run having moved", () => {
    expect(controlMoved(new ApiError("server", 500, "x", "run_finished"))).toBe(false);
    expect(controlMoved(new Error("run_finished"))).toBe(false);
    expect(controlMoved(null)).toBe(false);
  });
});

describe("the store switch", () => {
  function held(paused: boolean, by = { kind: "owner", id: "o" }, at = ASKED): StoreControl {
    return { paused, changed_by: by, changed_at: at, spans: [], version: 1 };
  }
  const MONTH = { kind: "controller", id: "month-limit" };

  it("is held, held by the month, open, or unknown", () => {
    expect(storeView(held(true))).toEqual({ kind: "held", since: ASKED });
    expect(storeView(held(false))).toEqual({ kind: "open" });
    expect(storeView(held(true, MONTH))).toEqual({ kind: "month", since: ASKED });
    expect(storeView(null)).toEqual({ kind: "none" });
  });

  it("keeps the way out for any other controller actor or a month-limit id from another kind", () => {
    const other = { kind: "controller", id: "something-else" };
    expect(storeView(held(true, other)).kind).toBe("held");
    expect(storeView(held(true, { kind: "owner", id: "month-limit" })).kind).toBe("held");
  });

  it("an open store reads as open whoever last changed it", () => {
    expect(storeView(held(false, MONTH))).toEqual({ kind: "open" });
  });

  it("words the month banner with the UTC month of the hold", () => {
    expect(monthLine("2026-11-15T10:00:00Z", IN_NOVEMBER)).toBe(
      "The model spending limit for November 2026 is reached. No run starts new work until next month, or until the loop is started again with a larger limit. Finished work is still published.",
    );
    expect(holdLine({ kind: "month", since: "2026-11-15T10:00:00Z" }, IN_NOVEMBER)).toBe(
      monthLine("2026-11-15T10:00:00Z", IN_NOVEMBER),
    );
    expect(holdLine({ kind: "open" }, 0)).toBeNull();
    expect(holdLine({ kind: "none" }, 0)).toBeNull();
  });

  it("stops promising next month once the month has turned", () => {
    const since = "2026-11-28T10:00:00Z";
    expect(monthLine(since, Date.parse("2026-12-01T00:00:00Z"))).toBe(
      "The model spending limit for November 2026 was reached and the month has turned. The loop lifts this pause on its next check if the limit funds a request, and otherwise keeps it until the loop is started again with a larger limit. Finished work is still published.",
    );
    expect(monthLine(since, Date.parse("2026-11-30T23:59:59Z"))).toContain("until next month");
    const later = Date.parse("2027-01-02T00:00:00Z");
    expect(holdLine({ kind: "month", since }, later)).toBe(monthLine(since, later));
  });

  it("drops the month from the banner when the time does not parse", () => {
    const words =
      "The model spending limit is reached. No run starts new work until next month, or until the loop is started again with a larger limit. Finished work is still published.";
    expect(monthName("not a time")).toBeNull();
    expect(monthLine("not a time", IN_NOVEMBER)).toBe(words);
    expect(monthLine("", IN_NOVEMBER)).toBe(words);
  });

  it("writes the month in UTC across a year boundary", () => {
    expect(monthName("2026-12-31T23:59:59Z")).toBe("December 2026");
    expect(monthName("2027-01-01T00:00:00Z")).toBe("January 2027");
    expect(monthName("2026-12-31T23:30:00-05:00")).toBe("January 2027");
  });

  it("words the banner with the time since the pause", () => {
    const now = Date.parse(ASKED) + 3 * 60_000;
    expect(heldLine(ASKED, now)).toBe(
      "Everything was paused 3 min ago. No run starts new work until you resume.",
    );
    expect(heldLine(ASKED, Date.parse(ASKED))).toBe(
      "Everything was paused just now. No run starts new work until you resume.",
    );
  });

  it.each([
    [{ kind: "open" }, { kind: "held", since: ASKED }, "Everything is paused."],
    [{ kind: "held", since: ASKED }, { kind: "open" }, "Runs may work again."],
    [null, { kind: "held", since: ASKED }, null],
    [{ kind: "none" }, { kind: "held", since: ASKED }, null],
    [{ kind: "held", since: ASKED }, { kind: "none" }, null],
    [{ kind: "open" }, { kind: "open" }, null],
    [
      { kind: "open" },
      { kind: "month", since: ASKED },
      "The spending limit for the month is reached.",
    ],
    [
      { kind: "held", since: ASKED },
      { kind: "month", since: ASKED },
      "The spending limit for the month is reached.",
    ],
    [{ kind: "month", since: ASKED }, { kind: "open" }, "Runs may work again."],
    [{ kind: "month", since: ASKED }, { kind: "held", since: ASKED }, "Everything is paused."],
    [{ kind: "month", since: ASKED }, { kind: "month", since: ASKED }, null],
    [{ kind: "none" }, { kind: "month", since: ASKED }, null],
  ] as const)("announces %j then %j as %j", (before, after, words) => {
    expect(storeAnnouncement(before, after)).toBe(words);
  });
});
