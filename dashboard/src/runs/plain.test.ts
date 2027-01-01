import { describe, expect, it } from "vitest";
import type {
  AttemptRecord,
  CheckRecord,
  LiveAttempt,
  RunDetail,
  RunState,
  RunTask,
} from "../api/types.ts";
import { publishView } from "../publish/state.ts";
import { breaksLine, passedLine, restLine, spentLine, stateLine, workingLine } from "./plain.ts";

function detail(state: RunState, extra: Partial<RunDetail> = {}): RunDetail {
  return {
    run: {
      run_id: "0194f5a0-0000-7000-8000-000000000001",
      project_id: "p",
      repository: "o/r",
      source_commit: "a".repeat(40),
      target_branch: "main",
      budget_total_usd: "14.00",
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
    estimate: null,
    carry: null,
    carry_damaged: false,
    breaker: null,
    breaker_damaged: false,
    damaged: [],
    hints: [],
    live: [],
    ...extra,
  };
}

function attempt(state: string, cost: string): AttemptRecord {
  return {
    attempt_id: "a-1",
    number: 1,
    state,
    failure_category: null,
    detail: "",
    checks: [],
    evidence: {
      model: null,
      effort: null,
      turns: null,
      requests: null,
      input_tokens: null,
      output_tokens: null,
      ledger_usd: cost,
    },
  };
}

function task(id: string, state: string | null, attempts: AttemptRecord[] = []): RunTask {
  return {
    id,
    kind: "code",
    depends_on: [],
    environment: "shell@project",
    route_policy: "standard-code@1",
    model_budget_usd: "1.00",
    checks: [],
    record: state === null ? null : { state, blocker: "" },
    attempts,
  };
}

const passed: CheckRecord = { check_id: "c", outcome: "passed", detail: "" };

const line = (found: RunDetail): string => stateLine(found, publishView(found), false);

const question = {
  question_id: "q",
  run_id: "r",
  task_id: "api",
  attempt_id: "api-1",
  kind: "scope",
  text: "Which?",
  choices: [],
  asked_by: "worker",
  asked_at: "2026-11-27T09:00:00Z",
  state: "pending" as const,
  answer: null,
  answered_by: null,
  answered_at: null,
  version: 1,
};

describe("stateLine", () => {
  it.each<[RunState, string]>([
    ["draft", "This run is waiting to start and needs nothing from you."],
    ["preflight", "This run is waiting to start and needs nothing from you."],
    ["ready", "This run is waiting to start and needs nothing from you."],
    ["queued", "This run is waiting to start and needs nothing from you."],
    ["running", "This run is working and needs nothing from you."],
    ["verifying", "This run is checking the work and needs nothing from you."],
    ["needs_input", "This run is waiting to carry on."],
    ["paused", "This run is paused until you resume it."],
    ["publishing", "The work is done and waits for you to publish it."],
    ["merged", "This run is done and merged, so nothing is needed from you."],
    ["incomplete", "This run ended with work left undone, and nothing more happens on its own."],
    ["failed", "This run failed, and nothing more happens on its own."],
    ["cancelled", "This run was cancelled, so nothing is needed from you."],
    ["completed_with_pr", "This run is done."],
  ])("says where a %s run stands", (state, words) => {
    expect(line(detail(state))).toBe(words);
  });

  it("says a queued run that has begun is waiting to carry on", () => {
    const tasks = [task("api", "accepted", [attempt("accepted", "0.10")])];
    expect(line(detail("queued", { tasks }))).toBe(
      "This run is waiting to carry on and needs nothing from you.",
    );
  });

  it("says a run is held by a pause on every run or an unreadable request", () => {
    const running = detail("running");
    expect(stateLine(running, publishView(running), true)).toBe(
      "This run starts no new work while everything is paused.",
    );
    expect(line(detail("running", { control_damaged: true }))).toBe(
      "This run is held until its last request can be read.",
    );
  });

  it("keeps the pause in view beside a question, and knows a resume was asked", () => {
    expect(line(detail("paused", { questions: [question] }))).toBe(
      "This run is paused and has a question, so it needs your answer and a resume.",
    );
    const control = {
      run_id: "r",
      wanted: "running" as const,
      requested_by: { kind: "owner", id: "o" },
      requested_at: "2026-11-27T09:00:00Z",
      version: 1,
      pending: true,
    };
    expect(line(detail("paused", { control }))).toBe(
      "This run is about to resume, so nothing is needed from you.",
    );
  });

  it("points at a pull request left open on a run that ended", () => {
    const publish_request = {
      run_id: "r",
      requested_by: { kind: "owner", id: "o" },
      requested_at: "2026-11-27T09:00:00Z",
      run_version: 4,
      problem: "A pull request is open at https://example.com/pull/1, close it",
      attempted_at: null,
    };
    expect(line(detail("cancelled", { publish_request }))).toBe(
      "This run has ended, and a pull request of it may need your attention.",
    );
  });

  it("asks for a review once there is a pull request", () => {
    const found = detail("completed_with_pr", { pull_request: "https://example.com/pull/1" });
    expect(line(found)).toBe("This run is done, and its pull request is yours to review.");
  });

  it("asks for the answer a question waits on, but not once the run has ended", () => {
    const questions = [question];
    expect(line(detail("needs_input", { questions }))).toBe("This run is waiting for your answer.");
    expect(line(detail("running", { questions }))).toBe(
      "This run is still working, and it needs your answer.",
    );
    expect(line(detail("failed", { questions }))).toMatch(/^This run failed/);
  });

  it("follows the publish request", () => {
    const request = {
      run_id: "r",
      requested_by: { kind: "owner", id: "o" },
      requested_at: "2026-11-27T09:00:00Z",
      run_version: 4,
      problem: null,
      attempted_at: null,
    };
    expect(line(detail("publishing", { publish_request: request }))).toBe(
      "The pull request is being opened, so nothing is needed from you.",
    );
    const failed = { ...request, problem: "no" };
    expect(line(detail("publishing", { publish_request: failed }))).toBe(
      "Publishing failed and needs you to try again.",
    );
  });
});

describe("spentLine", () => {
  it("adds finished attempts and the breaker", () => {
    const tasks = [
      task("api", "ready", [attempt("rejected", "0.4918")]),
      task("cli", "accepted", [attempt("accepted", "1.7028")]),
    ];
    const breaker = {
      ended: "finished" as const,
      spent_usd: "0.31",
      spent_up_to: false,
      probes: [],
    };
    expect(spentLine(detail("running", { tasks, breaker }))).toBe(
      "Spent $2.50 of the $14.00 budget so far.",
    );
    expect(spentLine(detail("failed", { tasks }))).toBe("Spent $2.19 of the $14.00 budget.");
    expect(spentLine(detail("failed", { tasks, breaker: { ...breaker, spent_up_to: true } }))).toBe(
      "Spent up to $2.50 of the $14.00 budget.",
    );
    expect(spentLine(detail("failed", { tasks, breaker_damaged: true }))).toBe(
      "Spent at least $2.19 of the $14.00 budget.",
    );
  });

  const running: AttemptRecord = { ...attempt("running", "0"), number: 2, evidence: null };
  const said: LiveAttempt = {
    task_id: "api",
    attempt: 2,
    step: "working",
    started_at: "2026-11-27T09:00:00Z",
    at: "2026-11-27T09:05:00Z",
    last_request_at: null,
    calling: false,
    spent_usd: "0.420000000",
    stale: false,
  };
  const line = (attempts: AttemptRecord[], live: LiveAttempt[]): string =>
    spentLine(detail("running", { tasks: [task("api", "running", attempts)], live }));

  it("counts what an attempt under way has spent", () => {
    expect(line([running], [said])).toBe("Spent $0.42 of the $14.00 budget so far.");
  });

  it("adds it to what finished attempts spent", () => {
    expect(line([attempt("rejected", "0.50"), running], [said])).toBe(
      "Spent $0.92 of the $14.00 budget so far.",
    );
  });

  it("counts an attempt once when its record and its live figure both show", () => {
    const recorded = { ...attempt("running", "0.45"), number: 2 };
    expect(line([recorded], [said])).toBe("Spent $0.45 of the $14.00 budget so far.");
    const stale = { ...said, stale: true };
    expect(line([recorded], [stale])).toBe("Spent $0.45 of the $14.00 budget so far.");
  });

  it("takes the live figure over the zero an unfinished attempt's record holds", () => {
    const provisional = { ...attempt("running", "0.00"), number: 2 };
    expect(line([provisional], [said])).toBe("Spent $0.42 of the $14.00 budget so far.");
  });

  it("says at least when a counted figure is stale", () => {
    expect(line([running], [{ ...said, stale: true }])).toBe(
      "Spent at least $0.42 of the $14.00 budget so far.",
    );
  });

  it("adds nothing and changes no wording without a live figure for the attempt", () => {
    const finished = attempt("rejected", "0.50");
    expect(line([finished, running], [])).toBe("Spent $0.50 of the $14.00 budget so far.");
    expect(line([finished, running], [{ ...said, attempt: 1, stale: true }])).toBe(
      "Spent $0.50 of the $14.00 budget so far.",
    );
  });
});

describe("what is being worked on, has passed and is left", () => {
  const tasks = [task("api", "accepted"), task("cli", "running"), task("guide", null)];

  it("names the tasks in each", () => {
    const found = detail("running", { tasks });
    expect(workingLine(found)).toBe("Working on cli.");
    expect(passedLine(found)).toBe("1 of 3 tasks accepted (api).");
    expect(restLine(found)).toBe("1 waiting (guide).");
  });

  it("counts blocked and failed tasks, and names three at most", () => {
    const found = detail("incomplete", {
      tasks: ["a", "b", "c", "d"].map((id) => task(id, "failed")).concat(task("e", "blocked")),
    });
    expect(workingLine(found)).toBe("Nothing is being worked on.");
    expect(passedLine(found)).toBe("No task was accepted.");
    expect(restLine(found)).toBe("1 blocked (e), 4 failed (a, b, c and 1 more).");
  });

  it("says so when nothing is left and the combined change passed", () => {
    const candidate = { base_commit: "a", head: "b", integrated: [], checks: [passed] };
    const found = detail("publishing", { tasks: [task("api", "accepted")], candidate });
    expect(workingLine(found)).toBe("Nothing is being worked on right now.");
    expect(passedLine(found)).toBe(
      "1 of 1 task accepted (api), and the combined change passed its checks.",
    );
    expect(restLine(found)).toBe("Nothing is waiting or failed.");
  });

  it("says the combined change is being checked or did not pass", () => {
    const candidate = {
      base_commit: "a",
      head: "b",
      integrated: [],
      checks: [{ ...passed, outcome: "failed" }],
    };
    const found = detail("verifying", { tasks: [task("api", "accepted")], candidate });
    expect(workingLine(found)).toBe("Checking the combined change.");
    expect(restLine(found)).toBe("The combined change did not pass its checks.");
  });

  it("names a task that is splitting until a sub-task runs", () => {
    const parent = { ...task("api", "splitting"), plan: { summary: "s", tasks: ["api-a"] } };
    expect(workingLine(detail("running", { tasks: [parent, task("api-a", "pending")] }))).toBe(
      "Working on api.",
    );
    expect(workingLine(detail("running", { tasks: [parent, task("api-a", "running")] }))).toBe(
      "Working on api-a.",
    );
  });

  it("names nothing as worked on while the run is not working", () => {
    for (const state of ["paused", "needs_input", "queued"] as const) {
      const found = detail(state, { tasks: [task("api", "verifying"), task("b", "splitting")] });
      expect(workingLine(found)).toBe("Nothing is being worked on right now.");
    }
  });

  it("mentions a break that failed twice and nothing weaker", () => {
    const probe = {
      finding: "broke" as const,
      reproduced: true,
      exit_status: 1,
      command: "c",
      detail: "",
    };
    const breaker = {
      ended: "finished" as const,
      spent_usd: null,
      spent_up_to: false,
      probes: [probe],
    };
    expect(breaksLine(detail("publishing", { breaker }))).toBe(
      "Trying to break the result found 1 confirmed problem, listed under Details.",
    );
    const claimed = { ...breaker, probes: [{ ...probe, reproduced: false }] };
    expect(breaksLine(detail("publishing", { breaker: claimed }))).toBeNull();
  });
});
