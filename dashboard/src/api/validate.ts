import type { Page, RunDetail, RunEvent, RunRecord } from "./types.ts";

type Obj = Record<string, unknown>;

export class MalformedError extends Error {
  constructor(what: string) {
    super(`The API sent ${what} in a shape this page does not understand.`);
    this.name = "MalformedError";
  }
}

function obj(value: unknown, what: string): Obj {
  if (typeof value !== "object" || value === null || Array.isArray(value)) {
    throw new MalformedError(what);
  }
  return value as Obj;
}

function list(value: unknown, what: string): unknown[] {
  if (!Array.isArray(value)) throw new MalformedError(what);
  return value;
}

function strings(record: Obj, keys: string[], what: string): void {
  for (const key of keys) {
    if (typeof record[key] !== "string") throw new MalformedError(what);
  }
}

const RUN_KEYS = [
  "run_id",
  "project_id",
  "repository",
  "source_commit",
  "target_branch",
  "budget_total_usd",
  "state",
  "submitted_at",
  "updated_at",
  "deadline_at",
];

function checks(value: unknown, what: string): void {
  for (const check of list(value, what)) strings(obj(check, what), ["check_id", "outcome"], what);
}

function run(value: unknown): RunRecord {
  const record = obj(value, "a run");
  strings(record, RUN_KEYS, "a run");
  return record as unknown as RunRecord;
}

function page(value: unknown, what: string): Page<unknown> {
  const body = obj(value, what);
  const items = list(body["items"], what);
  const next = body["next"];
  if (next !== null && typeof next !== "string") throw new MalformedError(what);
  return { items, next };
}

export function runPage(value: unknown): Page<RunRecord> {
  const { items, next } = page(value, "the run list");
  return { items: items.map(run), next };
}

export function eventPage(value: unknown): Page<RunEvent> {
  const { items, next } = page(value, "the event list");
  for (const item of items) {
    const event = obj(item, "an event");
    strings(event, ["at", "new_state", "rationale", "entity"], "an event");
    strings(obj(event["actor"], "an event"), ["kind"], "an event");
  }
  return { items: items as RunEvent[], next };
}

export function runDetail(value: unknown): RunDetail {
  const body = obj(value, "a run");
  const record = run(body["run"]);
  const tasks = list(body["tasks"], "a run's tasks");
  for (const item of tasks) {
    const task = obj(item, "a task");
    strings(task, ["id", "kind"], "a task");
    list(task["depends_on"], "a task");
    list(task["checks"], "a task");
    for (const attempt of list(task["attempts"], "a task")) {
      const a = obj(attempt, "an attempt");
      strings(a, ["state"], "an attempt");
      checks(a["checks"], "an attempt");
    }
    if (task["record"] !== null) strings(obj(task["record"], "a task"), ["state"], "a task");
  }
  const candidate = body["candidate"];
  if (candidate !== null) {
    const c = obj(candidate, "a candidate");
    strings(c, ["head", "base_commit"], "a candidate");
    list(c["integrated"], "a candidate");
    checks(c["checks"], "a candidate");
  }
  const pr = body["pull_request"];
  if (pr !== null && typeof pr !== "string") throw new MalformedError("a pull request");
  return { run: record, tasks, candidate, pull_request: pr } as unknown as RunDetail;
}
