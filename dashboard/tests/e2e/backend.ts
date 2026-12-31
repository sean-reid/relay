// The real stack, started by tests/real/harness.py: the API under uvicorn over DynamoDB Local and
// RustFS, the local identity provider, and a static server for the built dashboard. The control
// server seeds runs through the real code paths and adjusts the identity provider.
function port(variable: string): string {
  const value = process.env[variable];
  if (!value) throw new Error(`${variable} is not set; playwright.config.ts sets it`);
  return value;
}

const ports = {
  dashboard: port("E2E_DASHBOARD_PORT"),
  api: port("E2E_API_PORT"),
  auth: port("E2E_IDP_PORT"),
  control: port("E2E_CONTROL_PORT"),
};

export const urls = {
  dashboard: `http://localhost:${ports.dashboard}`,
  api: `http://localhost:${ports.api}`,
  auth: `http://127.0.0.1:${ports.auth}`,
  control: `http://localhost:${ports.control}`,
};

export interface Seeded {
  question: string;
  publishing: string;
  running: string;
  pullRequest: string;
  failed: string;
  cancelled: string;
}

async function control<T>(path: string, body: unknown = {}): Promise<T> {
  const response = await fetch(`${urls.control}${path}`, {
    method: "POST",
    body: JSON.stringify(body),
  });
  if (!response.ok)
    throw new Error(`${path} answered ${response.status}: ${await response.text()}`);
  return (await response.json()) as T;
}

async function seeded<T>(scenario: string): Promise<T> {
  return (await control<{ ids: T }>("/seed", { scenario })).ids;
}

/** One run in each state the Runs screen groups. */
/** A running run with three tasks under way: one just heard from, one silent, one gone quiet. */
export const seedLive = async (): Promise<string> => (await seeded<{ live: string }>("live")).live;

export const seedDefault = (): Promise<Seeded> => seeded<Seeded>("default");

/** The default runs and 60 more that merged, so the list needs a second page. */
export const seedPaged = (): Promise<Seeded & { archive: string[] }> =>
  seeded<Seeded & { archive: string[] }>("paged");

/** A run whose history is the submission and 30 numbered moves. */
export const seedLong = async (): Promise<string> => (await seeded<{ long: string }>("long")).long;

/** A run whose history is the submission and 450 numbered moves. */
export const seedLongLarge = async (): Promise<string> =>
  (await seeded<{ long: string }>("long-large")).long;

export interface Spent {
  retried: string;
}

/** The default runs plus attempts with evidence on two models, a rejected one, a provisional
 * record that still holds funds, and a record from the previous month. */
export const seedSpend = (): Promise<Seeded & Spent> => seeded<Seeded & Spent>("spend");

/** The spend scenario and one evidence object that is not JSON. */
export const seedUnusable = (): Promise<Seeded & Spent> => seeded<Seeded & Spent>("unusable");

export interface Escalated {
  escalated: string;
  poolSpent: string;
}

/** The default runs and two with an escalation pool: a task accepted on rung 1 with the pool partly
 * spent, and one whose pool is spent so a second task failed on rung 0. */
export const seedEscalation = (): Promise<Seeded & Escalated> =>
  seeded<Seeded & Escalated>("escalation");

export interface Advised {
  advised: string;
  unadvised: string;
}

/** The default runs and two submitted with an estimate: one with chances of passing, one whose
 * routing service said nothing. */
export const seedAdvice = (): Promise<Seeded & Advised> => seeded<Seeded & Advised>("advice");

/** The default runs, rebuilt for every test because the tests here ask to publish them. */
export const seedPublish = (): Promise<Seeded> => seeded<Seeded>("publish");

/** The default runs, with the failed run's stored record overwritten by text that does not load. */
export const seedDamagedRun = (): Promise<Seeded> => seeded<Seeded>("damaged-run");

/** The default runs and a running one whose stored manifest does not load. Rebuilt for every test
 * because the tests here ask to cancel it. */
export const seedDamagedManifest = (): Promise<Seeded & { manifest: string }> =>
  seeded<Seeded & { manifest: string }>("damaged-manifest");

export interface Controlled extends Seeded {
  paused: string;
  ready: string;
  damaged: string;
}

/** The default runs, a paused run, a ready one, and a running one whose stored request does not load. Rebuilt
 * for every test because the tests here ask to pause, resume and cancel them. */
export const seedControl = (): Promise<Controlled> => seeded<Controlled>("control");

/** The worker loop's month limit pauses the store: the real control record, set by controller/month-limit. */
export async function holdMonth(): Promise<void> {
  await control("/hold-month");
}

export interface WorkerSetting {
  state: "none" | "starting" | "working" | "asleep" | "silent";
  step?: string;
  reason?: "idle" | "month" | "owner";
  wakeInMinutes?: number;
  sleptMinutesAgo?: number;
  lateBeat?: boolean;
  requestedMinutesAgo?: number;
  silentMinutes?: number;
  stopped?: boolean;
  alert?: "no_heartbeat" | "start_failed" | "update_failed";
  slots?: { run: string; task?: string; minutesAgo: number; limitMinutes: number }[];
  waiting?: { run: string; task?: string; reason: string }[];
}

/** Writes the worker's lifecycle record through the store's API, replacing whatever was there. */
export async function workerIs(setting: WorkerSetting): Promise<void> {
  await control("/worker", setting);
}

export interface Pass {
  lines: string[];
  failed: boolean;
}

/** The machine holding the repository looks for requests and publishes them. */
export async function publisherActs(): Promise<Pass> {
  return control<Pass>("/publisher/act");
}

/** Puts the run's branch on the remote at another commit, so publishing it fails. */
export async function publisherTakesBranch(run: string): Promise<void> {
  await control("/publisher/take", { run });
}

export async function publisherReleasesBranch(run: string): Promise<void> {
  await control("/publisher/release", { run });
}

/** The controller carries out the run's pending request, and says the state the run is now in. */
export async function requestApplied(run: string): Promise<string> {
  return (await control<{ state: string }>("/publisher/apply", { run })).state;
}

/** The controller moves the run to `state`, a move publishing allows, such as "paused". */
export async function runMoved(run: string, state: string): Promise<void> {
  await control("/publisher/move", { run, state });
}

/** The run goes back to verifying and on to publishing, so every page showing it is stale. */
export async function runReverified(run: string): Promise<void> {
  await control("/publisher/reverify", { run });
}
export interface Asked {
  choices: string;
  plain: string;
  stuck: string;
  long: string;
}

/** Four runs waiting on the owner, each asked by a real carry, oldest question first: a worker's
 * question with choices, one without, the controller's own "Try again" or "Stop this task", and one
 * of 3000 characters. Rebuilt for every test because the tests answer them. */
export const seedQuestions = (): Promise<Asked> => seeded<Asked>("questions");

/** One run with a default answer after 8 hours, whose worker's question names its default. */
export const seedDefaultQuestion = (): Promise<{ defaulted: string }> =>
  seeded<{ defaulted: string }>("questions-default");

/** One run whose worker's question lists its options in the text and has no choices. */
export const seedInlineQuestion = (): Promise<{ inline: string }> =>
  seeded<{ inline: string }>("questions-inline");

/** One run whose api task took a hint, asked a question, and has a second hint waiting. */
export const seedHints = async (): Promise<string> =>
  (await seeded<{ hints: string }>("hints")).hints;

/** One run whose worker asked ten questions at once. */
export const seedManyQuestions = (): Promise<{ many: string }> =>
  seeded<{ many: string }>("questions-many");

/** One enduring run whose combined check kept being cut short, so it asks about the run. */
export const seedCombinedQuestion = (): Promise<{ combined: string }> =>
  seeded<{ combined: string }>("questions-combined");

/** Answers a question as another client would, so the page's copy of it is stale. */
export async function answeredElsewhere(
  run: string,
  question: string,
  text: string,
): Promise<void> {
  await control("/answer", { run, question, text });
}

/** Overwrites the run's stored question with text that does not load. */
export async function questionDamaged(run: string, question: string): Promise<void> {
  await control("/damage", { run, question });
}

/** The path a notification's link takes to answer the question, as the controller would send it,
 * or the path of its link for the choice at `option`. */
export async function noticeLink(run: string, question: string, option?: number): Promise<string> {
  return (await control<{ path: string }>("/link", { run, question, option })).path;
}

/** The controller works the run again, and says the state it ended in. */
export async function runWorked(run: string): Promise<string> {
  return (await control<{ state: string }>("/work", { run })).state;
}

/** One run whose project name and blocker are long and unbroken. */
export const seedWide = async (): Promise<{ wide: string }> => seeded<{ wide: string }>("wide");

/** One run that ended incomplete after its only attempt failed a check. */
export const seedGaveUp = (): Promise<{ gaveUp: string }> => seeded<{ gaveUp: string }>("gave-up");

/** One run whose only attempt was rejected on two checks: one that wrote nothing and one that wrote
 * 261 lines. */
export const seedCheckOutput = (): Promise<{ checked: string }> =>
  seeded<{ checked: string }>("check-output");

export const seedEmpty = async (): Promise<void> => {
  await seeded<object>("empty");
};

export const addFinished = async (count: number): Promise<void> => {
  await control("/add-finished", { count });
};

export const extendLong = async (events: number): Promise<void> => {
  await control("/extend-long", { events });
};

export interface IdpSettings {
  authorize_mode?: "ok" | "error";
  expires_in?: number;
  access_overrides?: Record<string, unknown>;
  revoke_status?: number;
}

export async function idpMode(settings: IdpSettings): Promise<void> {
  await control("/idp", settings);
}

export async function idpReset(): Promise<void> {
  await control("/idp/reset");
}

export async function idpState(): Promise<{
  tokenRequests: string[];
  revoked: string[];
  logouts: string[];
}> {
  const response = await fetch(`${urls.control}/idp`);
  return (await response.json()) as {
    tokenRequests: string[];
    revoked: string[];
    logouts: string[];
  };
}

export const stopApi = async (): Promise<void> => {
  await control("/api/stop");
};

export const DEFAULT_LIMIT = "5.00";

/** Restarts the API with the month limit set to `limit`, or unset with null. */
export const monthLimit = async (limit: string | null): Promise<void> => {
  await control("/api/limit", { limit });
};

export const startApi = async (): Promise<void> => {
  await control("/api/start");
};

/** How many delayed shell responses the server has finished sending since the delay was set. */
export async function shellServed(): Promise<number> {
  const response = await fetch(`${urls.dashboard}/__delay`);
  return ((await response.json()) as { served: number }).served;
}

export async function shellDelay(ms: number): Promise<void> {
  await fetch(`${urls.dashboard}/__delay?ms=${ms}`, { method: "POST" });
}

export interface Sample {
  running: string;
  asking: string;
  escalated: string;
  ready: string;
  csv: string;
  paging: string;
}

/** Six runs of a made-up project, for the public screenshots. */
export const seedSample = (): Promise<Sample> => seeded<Sample>("sample");

export interface Carrying {
  carrying: string;
  reopening: string;
  started: string;
  damaged: string;
  split: string;
  splitting: string;
}

/** The default runs and six made by real carries: one that took two tasks from an earlier run,
 * one whose changed check reopened two and whose carry was not tried, one whose changed install
 * reopened all three when it started, one whose stored carry record
 * was then damaged, a task that split and joined, and one left splitting with its first sub-task
 * accepted. */
export const seedCarrying = (): Promise<Seeded & Carrying> => seeded<Seeded & Carrying>("carrying");

export interface Breaking {
  carried: string;
  found: string;
  capped: string;
  unfinished: string;
  waiting: string;
  damaged: string;
}

/** The default runs and six with a breaker budget: one carried to a candidate with the controller's
 * own record, one whose breaker finished with findings of
 * every kind, one that ran out of budget, one that did not finish, one with no record yet, and one
 * whose record is damaged. */
export const seedBreaker = (): Promise<Seeded & Breaking> => seeded<Seeded & Breaking>("breaker");
