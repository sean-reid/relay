import type {
  Budget,
  DamagedRun,
  Page,
  PublishAnswer,
  PublishRequest,
  RunAnswer,
  RunControl,
  RunDetail,
  RunEvent,
  ListedSpend,
  RunItem,
  RunPage,
  RunRecord,
  RunSummary,
  StoreControl,
  TaskState,
} from "./types.ts";
import { count, list, MalformedError, obj, page, strings, type Obj } from "./shape.ts";
import { lenientBreaker } from "./validate-breaker.ts";
import { lenientCarry, lenientSplitFields } from "./validate-carry.ts";
import { lenientRunEscalation, lenientTaskEscalation } from "./validate-escalation.ts";
import { lenientRunEstimate } from "./validate-estimate.ts";
import { lenientHints } from "./validate-hints.ts";
import { lenientLive } from "./validate-live.ts";
import { damagedList, lenientQuestions } from "./validate-questions.ts";

export { MalformedError };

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

export const TASK_STATES: TaskState[] = [
  "pending",
  "ready",
  "running",
  "verifying",
  "blocked",
  "splitting",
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

function listedSpend(value: unknown): ListedSpend | null {
  if (typeof value !== "object" || value === null) return null;
  const { spent_usd: spent, stale } = value as Obj;
  if (typeof spent !== "string" || !MONEY.test(spent) || typeof stale !== "boolean") return null;
  return { spent_usd: spent, stale };
}

function runItem(value: unknown): RunItem {
  const item = obj(value, "a run");
  const record = run(item["run"]);
  const live = listedSpend(item["live"]);
  return {
    run: record,
    summary: summary(item["summary"], record.run_id),
    ...(live === null ? {} : { live }),
  };
}

/** The ids of runs the API could not load, or an empty list when the key is missing or not a list of ids. */
function damagedRuns(value: unknown): string[] {
  if (value === undefined) return [];
  if (!Array.isArray(value) || !value.every((id) => typeof id === "string")) {
    console.warn("ignoring a damaged-run list in an unknown shape");
    return [];
  }
  return value;
}

export function runPage(value: unknown): RunPage {
  const { items, next } = page(value, "the run list");
  const damaged = damagedRuns(obj(value, "the run list")["damaged"]);
  return { items: items.map(runItem), next, damaged };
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

const UNREADABLE_PARTS = ["record", "manifest", "records"];

function damagedRun(body: Obj): DamagedRun {
  const record = obj(body["run"], "a run");
  strings(record, ["run_id"], "a run");
  const found = obj(body["unreadable"], "a damaged run");
  const { part, state, cancel } = found;
  if (
    typeof part !== "string" ||
    !UNREADABLE_PARTS.includes(part) ||
    (state !== null && typeof state !== "string") ||
    typeof cancel !== "boolean"
  ) {
    throw new MalformedError("a damaged run");
  }
  if (part !== "record") strings(record, RUN_KEYS, "a run");
  return {
    run: record,
    unreadable: found,
    ...heldControl(body["control"] ?? null, body["control_damaged"]),
  } as unknown as DamagedRun;
}

export function runAnswer(value: unknown): RunAnswer {
  const body = obj(value, "a run");
  return obj(body["run"], "a run")["state"] === "damaged" ? damagedRun(body) : runDetail(body);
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
    const found = lenientTaskEscalation(task["escalation"]);
    if (found === undefined) delete task["escalation"];
    else task["escalation"] = found;
    lenientSplitFields(task);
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
    escalation: lenientRunEscalation(body["escalation"]),
    estimate: lenientRunEstimate(body["estimate"]),
    carry: lenientCarry(body["carry"]),
    carry_damaged: body["carry_damaged"] === true,
    ...lenientBreaker(body["breaker"]),
    publish_request: lenientRequest(request),
    ...heldControl(body["control"] ?? null, body["control_damaged"]),
    questions: lenientQuestions(body["questions"]),
    damaged: damagedList(body["damaged"]),
    hints: lenientHints(body["hints"]),
    live: lenientLive(body["live"]),
  } as unknown as RunDetail;
}

const USD = /^\d{1,15}\.\d{2,12}$/;

function money(record: Obj, keys: string[], what: string): void {
  for (const key of keys) {
    const value = record[key];
    if (typeof value !== "string" || !USD.test(value)) throw new MalformedError(what);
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

const WANTED = new Set(["paused", "running", "cancelled"]);

function actor(value: unknown, what: string): void {
  strings(obj(value, what), ["kind", "id"], what);
}

export function runControl(value: unknown): RunControl {
  const control = obj(value, "a run's control");
  strings(control, ["run_id", "wanted", "requested_at"], "a run's control");
  if (!WANTED.has(control["wanted"] as string)) throw new MalformedError("a run's control");
  actor(control["requested_by"], "a run's control");
  count(control, "version", "a run's control");
  if (typeof control["pending"] !== "boolean") throw new MalformedError("a run's control");
  return control as unknown as RunControl;
}

/** A control the page cannot read is a damaged one: no buttons, and the damaged line says so. */
function heldControl(
  value: unknown,
  flag: unknown,
): { control: RunControl | null; control_damaged: boolean } {
  const damaged = damagedFlag(flag);
  if (value === null) return { control: null, control_damaged: damaged };
  try {
    return { control: runControl(value), control_damaged: damaged };
  } catch (error) {
    if (!(error instanceof MalformedError)) throw error;
    console.warn("a run control the API sent was not understood and is shown as damaged");
    return { control: null, control_damaged: true };
  }
}

function damagedFlag(value: unknown): boolean {
  if (value === undefined) return false;
  if (typeof value !== "boolean") throw new MalformedError("a run");
  return value;
}

export function storeControl(value: unknown): StoreControl {
  const control = obj(value, "the store's control");
  strings(control, ["changed_at"], "the store's control");
  if (typeof control["paused"] !== "boolean") throw new MalformedError("the store's control");
  actor(control["changed_by"], "the store's control");
  count(control, "version", "the store's control");
  for (const span of list(control["spans"], "the store's control")) {
    const ends = list(span, "the store's control");
    const [start, end] = ends;
    const closed = end === null || typeof end === "string";
    if (ends.length !== 2 || typeof start !== "string" || !closed) {
      throw new MalformedError("the store's control");
    }
  }
  return control as unknown as StoreControl;
}
