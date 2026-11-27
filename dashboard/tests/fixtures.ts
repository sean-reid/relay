// Records in the exact JSON the domain models dump, and the run report shape of
// GET /runs/{id}. Builders take overrides so a test names only what it cares about.

export const SHA = "ab4e3bc0123456789abcdef0123456789abcdef0";
export const HEAD = "7d1e0c20123456789abcdef0123456789abcdef0";
export const REVISION = "5".repeat(64);

export interface Seed {
  run: Record<string, unknown>;
  tasks: Record<string, unknown>[];
  candidate: Record<string, unknown> | null;
  pull_request: string | null;
  events: Record<string, unknown>[];
}

const iso = (offsetMs: number, now: number): string => new Date(now + offsetMs).toISOString();
const MIN = 60_000;
const HOUR = 60 * MIN;

export function runRecord(
  run_id: string,
  state: string,
  over: Record<string, unknown> = {},
  now = Date.now(),
): Record<string, unknown> {
  return {
    schema_version: "1.0",
    run_id,
    idempotency_key: `key-${run_id}`,
    project_id: "relay-demo",
    repository: "sean-reid/relay-demo",
    source_commit: SHA,
    target_branch: "main",
    input_revision: REVISION,
    manifest_sha256: "6".repeat(64),
    budget_total_usd: "1.000000000",
    state,
    version: 4,
    submitted_at: iso(-6 * HOUR, now),
    updated_at: iso(-14 * MIN, now),
    deadline_at: iso(5 * HOUR, now),
    ...over,
  };
}

export function event(
  run_id: string,
  prior: string,
  next: string,
  rationale: string,
  at: string,
  over: Record<string, unknown> = {},
): Record<string, unknown> {
  return {
    event_id: crypto.randomUUID(),
    at,
    actor: { kind: "controller", id: "controller-1" },
    entity: "run",
    run_id,
    task_id: null,
    attempt_id: null,
    input_revision: REVISION,
    policy_version: null,
    model_version: null,
    prior_state: prior,
    new_state: next,
    prior_version: 0,
    new_version: 1,
    rationale,
    evidence: [],
    ...over,
  };
}

export function check(check_id: string, outcome = "passed", detail = ""): Record<string, unknown> {
  return {
    check_id,
    version: 1,
    adapter: "command",
    outcome,
    commit: HEAD,
    argv: ["true"],
    exit_status: outcome === "passed" ? 0 : 1,
    detail,
    output: null,
    output_sha256: null,
  };
}

export function attempt(
  run_id: string,
  task_id: string,
  number: number,
  state: string,
  over: Record<string, unknown> = {},
  now = Date.now(),
): Record<string, unknown> {
  return {
    schema_version: "1.0",
    run_id,
    task_id,
    attempt_id: `${task_id}-${number}`,
    number,
    input_revision: REVISION,
    state,
    version: 3,
    holder: "worker-1",
    fencing_token: 1,
    base_commit: SHA,
    result: null,
    checks: [],
    failure_category: null,
    detail: "",
    updated_at: iso(-20 * MIN, now),
    evidence: null,
    ...over,
  };
}

export function task(
  run_id: string,
  id: string,
  state: string | null,
  attempts: Record<string, unknown>[] = [],
  over: Record<string, unknown> = {},
  now = Date.now(),
): Record<string, unknown> {
  return {
    id,
    kind: "code",
    depends_on: [],
    environment: "python@1",
    route_policy: "standard@1",
    model_budget_usd: "0.500000000",
    checks: ["pytest", "scope", "hygiene"],
    record:
      state === null
        ? null
        : {
            schema_version: "1.0",
            run_id,
            task_id: id,
            input_revision: REVISION,
            state,
            version: 2,
            attempts: attempts.length,
            semantic_attempts: attempts.length,
            infrastructure_retries: 0,
            lease: null,
            accepted_commit: state === "accepted" ? HEAD : null,
            blocker: "",
            updated_at: iso(-30 * MIN, now),
            ...over,
          },
    attempts,
  };
}

export function candidate(run_id: string, moved = true): Record<string, unknown> {
  return {
    schema_version: "1.0",
    run_id,
    base_commit: SHA,
    head: moved ? HEAD : SHA,
    integrated: moved
      ? [
          {
            task_id: "iso-duration",
            attempt_id: "iso-duration-1",
            candidate_commit: HEAD,
            head: HEAD,
          },
        ]
      : [],
    checks: [check("combined")],
  };
}

export function bare(run_id: string, state: string, over: Record<string, unknown> = {}): Seed {
  const at = new Date().toISOString();
  return {
    run: runRecord(run_id, state, over),
    tasks: [],
    candidate: null,
    pull_request: null,
    events: [
      event(run_id, "ready", "queued", "the owner submitted this exact revision", at, {
        actor: { kind: "owner", id: "sub-1" },
      }),
    ],
  };
}

export const IDS = {
  question: "11111111-aaaa-4aaa-8aaa-000000000001",
  publishing: "c6bbaccc-aaaa-4aaa-8aaa-000000000002",
  running: "33333333-aaaa-4aaa-8aaa-000000000003",
  pullRequest: "44444444-aaaa-4aaa-8aaa-000000000004",
  failed: "55555555-aaaa-4aaa-8aaa-000000000005",
  cancelled: "66666666-aaaa-4aaa-8aaa-000000000006",
  long: "77777777-aaaa-4aaa-8aaa-000000000007",
  unknown: "99999999-aaaa-4aaa-8aaa-000000000009",
} as const;

export const PR_URL = "https://github.com/sean-reid/relay-demo/pull/12";

function iso8601(
  id: string,
  now: number,
  state: string,
  history: [string, string, string, number][],
): Seed {
  const evidence = {
    model: "sonnet",
    effort: "medium",
    turns: 5,
    requests: 3,
    input_tokens: 40792,
    output_tokens: 3058,
    subject_replaced: false,
    ledger_usd: "0.079200000",
  };
  return {
    run: runRecord(
      id,
      state,
      { project_id: "iso-durations", updated_at: iso(-6 * HOUR, now) },
      now,
    ),
    tasks: [
      task(
        id,
        "iso-duration",
        "accepted",
        [
          attempt(
            id,
            "iso-duration",
            1,
            "accepted",
            {
              checks: [check("pytest"), check("scope"), check("hygiene")],
              evidence,
            },
            now,
          ),
        ],
        {},
        now,
      ),
      task(id, "docs", "running", [attempt(id, "docs", 1, "running", {}, now)], {}, now),
      task(id, "fixtures", null, [], {}, now),
    ],
    candidate: candidate(id),
    pull_request: state === "completed_with_pr" ? PR_URL : null,
    events: history.map(([from, to, why, ago], i) =>
      event(id, from, to, why, iso(-ago * MIN, now), { prior_version: i, new_version: i + 1 }),
    ),
  };
}

export function scenario(now = Date.now()): Seed[] {
  const history: [string, string, string, number][] = [
    ["ready", "queued", "the owner submitted this exact revision", 360],
    ["queued", "running", "the controller took the run", 355],
    ["running", "verifying", "every task was accepted", 20],
    ["verifying", "publishing", "the combined candidate passed every check", 14],
  ];
  const question = bare(IDS.question, "needs_input", {
    project_id: "durations-weeks",
    updated_at: iso(-14 * MIN, now),
  });
  const running = bare(IDS.running, "running", {
    project_id: "store-seam",
    repository: "sean-reid/relay",
    updated_at: iso(-3 * MIN, now),
  });
  return [
    question,
    iso8601(IDS.publishing, now, "publishing", history),
    running,
    iso8601(IDS.pullRequest, now, "completed_with_pr", [
      ...history,
      ["publishing", "completed_with_pr", "the pull request was opened", 10],
    ]),
    bare(IDS.failed, "failed", { project_id: "durations-parse", updated_at: iso(-26 * HOUR, now) }),
    bare(IDS.cancelled, "cancelled", {
      project_id: "durations-second",
      updated_at: iso(-30 * HOUR, now),
    }),
  ];
}

export function finishedRuns(count: number, now = Date.now()): Seed[] {
  return Array.from({ length: count }, (_, i) =>
    bare(`aaaa${String(i).padStart(4, "0")}-bbbb-4bbb-8bbb-000000000000`, "merged", {
      project_id: `archive-${String(i).padStart(3, "0")}`,
      submitted_at: iso(-(48 + i) * HOUR, now),
      updated_at: iso(-(47 + i) * HOUR, now),
    }),
  );
}

export function longRun(count: number, now = Date.now()): Seed {
  const seed = bare(IDS.long, "running", { project_id: "long-history" });
  seed.events = Array.from({ length: count }, (_, i) =>
    event(IDS.long, "running", "running", `event ${i + 1}`, iso(-(count - i) * 1000, now), {
      prior_version: i,
      new_version: i + 1,
    }),
  );
  return seed;
}
