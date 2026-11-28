import type {
  Budget,
  Decision,
  Page,
  PublishAnswer,
  PublishRequest,
  RunDetail,
  RunEvent,
  RunItem,
  RunRecord,
  RunSummary,
  TaskState,
} from "./types.ts";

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

const TASK_STATES: TaskState[] = [
  "pending",
  "ready",
  "running",
  "verifying",
  "blocked",
  "accepted",
  "failed",
  "cancelled",
];
const MONEY = /^\d{1,9}(\.\d{1,9})?$/;

function wholeCount(value: unknown): value is number {
  return typeof value === "number" && Number.isInteger(value) && value >= 0;
}

/** The summary beside a run, or null when it is not one this page can show for that run. */
function summary(value: unknown, runId: string): RunSummary | null {
  if (value === null) return null;
  const record = typeof value === "object" && !Array.isArray(value) ? (value as Obj) : null;
  const counts = record?.["tasks"];
  const sound =
    record !== null &&
    record["run_id"] === runId &&
    typeof record["settled_usd"] === "string" &&
    MONEY.test(record["settled_usd"]) &&
    wholeCount(record["attempts"]) &&
    (record["blocker"] === null || typeof record["blocker"] === "string") &&
    typeof record["updated_at"] === "string" &&
    typeof counts === "object" &&
    counts !== null &&
    TASK_STATES.every((state) => wholeCount((counts as Obj)[state]));
  if (!sound) {
    console.warn("a run summary the API sent was not understood and is not shown", runId);
    return null;
  }
  return record as unknown as RunSummary;
}

function runItem(value: unknown): RunItem {
  const item = obj(value, "a run");
  const record = run(item["run"]);
  return { run: record, summary: summary(item["summary"], record.run_id) };
}

export function runPage(value: unknown): Page<RunItem> {
  const { items, next } = page(value, "the run list");
  return { items: items.map(runItem), next };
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
  const request = body["publish_request"] ?? null;
  return {
    run: record,
    tasks,
    candidate,
    pull_request: pr,
    publish_request: lenientRequest(request),
  } as unknown as RunDetail;
}

const USD = /^\d{1,15}\.\d{2,12}$/;

function money(record: Obj, keys: string[], what: string): void {
  for (const key of keys) {
    const value = record[key];
    if (typeof value !== "string" || !USD.test(value)) throw new MalformedError(what);
  }
}

function count(record: Obj, key: string, what: string): void {
  const value = record[key];
  if (typeof value !== "number" || !Number.isInteger(value) || value < 0) {
    throw new MalformedError(what);
  }
}

function spend(value: unknown, what: string, text: string[]): void {
  const record = obj(value, what);
  strings(record, text, what);
  money(record, ["settled_usd", "held_usd"], what);
  count(record, "attempts", what);
}

export function budget(value: unknown): Budget {
  const body = obj(value, "the budget");
  strings(body, ["month"], "the budget");
  if (!/^\d{4}-(0[1-9]|1[0-2])$/.test(body["month"] as string)) {
    throw new MalformedError("the budget");
  }
  if (body["limit_usd"] !== null) money(body, ["limit_usd"], "the budget");
  spend(body, "the budget", []);
  count(body, "accepted", "the budget");
  count(body, "unusable", "the budget");
  for (const item of list(body["by_model"], "the budget")) spend(item, "the budget", ["model"]);
  for (const item of list(body["by_run"], "the budget")) {
    spend(item, "the budget", ["run_id"]);
    const project = (item as Obj)["project_id"];
    if (project !== null && typeof project !== "string") throw new MalformedError("the budget");
  }
  return body as unknown as Budget;
}

const DECISION_TEXT = ["run_id", "project_id", "task_id", "attempt_id", "state", "chosen_by", "at"];
const DECISION_OPTIONAL_TEXT = ["route_policy", "model", "effort"];
const DECISION_OPTIONAL_COUNTS = ["turns", "requests", "input_tokens", "output_tokens"];

function decision(value: unknown): Decision {
  const record = obj(value, "a decision");
  strings(record, DECISION_TEXT, "a decision");
  for (const key of DECISION_OPTIONAL_TEXT) {
    if (record[key] !== null && typeof record[key] !== "string") {
      throw new MalformedError("a decision");
    }
  }
  for (const key of DECISION_OPTIONAL_COUNTS) {
    if (record[key] !== null) count(record, key, "a decision");
  }
  if (record["ledger_usd"] !== null) money(record, ["ledger_usd"], "a decision");
  count(record, "number", "a decision");
  if (typeof record["detail"] !== "string") throw new MalformedError("a decision");
  return record as unknown as Decision;
}

export function decisionPage(value: unknown): Page<Decision> {
  const { items, next } = page(value, "the decision list");
  return { items: items.map(decision), next };
}

function lenientRequest(value: unknown): PublishRequest | null {
  if (value === null) return null;
  try {
    return publishRequest(value);
  } catch (error) {
    if (!(error instanceof MalformedError)) throw error;
    console.warn("ignoring a publish request the API sent in an unknown shape");
    return null;
  }
}

export function publishRequest(value: unknown): PublishRequest {
  const request = obj(value, "a publish request");
  strings(request, ["run_id", "requested_at"], "a publish request");
  strings(obj(request["requested_by"], "a publish request"), ["kind", "id"], "a publish request");
  count(request, "run_version", "a publish request");
  for (const key of ["problem", "attempted_at"]) {
    if (request[key] !== null && typeof request[key] !== "string") {
      throw new MalformedError("a publish request");
    }
  }
  return request as unknown as PublishRequest;
}

export function publishAnswer(value: unknown): PublishAnswer {
  const body = obj(value, "a publish answer");
  return { run: run(body["run"]), publish_request: publishRequest(body["publish_request"]) };
}
