export type RunState =
  | "draft"
  | "preflight"
  | "ready"
  | "needs_input"
  | "queued"
  | "running"
  | "verifying"
  | "publishing"
  | "paused"
  | "merged"
  | "completed_with_pr"
  | "incomplete"
  | "failed"
  | "cancelled";

export interface RunRecord {
  run_id: string;
  project_id: string;
  repository: string;
  source_commit: string;
  target_branch: string;
  budget_total_usd: string;
  breaker_model_usd?: string | null;
  state: RunState;
  version: number;
  submitted_at: string;
  updated_at: string;
  deadline_at: string;
}

export type TaskState =
  | "pending"
  | "ready"
  | "running"
  | "verifying"
  | "blocked"
  | "splitting"
  | "accepted"
  | "failed"
  | "cancelled";

export interface RunSummary {
  run_id: string;
  tasks: Record<TaskState, number>;
  attempts: number;
  settled_usd: string;
  blocker: string | null;
  updated_at: string;
}

export interface ListedSpend {
  spent_usd: string;
  stale: boolean;
}

export interface RunItem {
  run: RunRecord;
  summary: RunSummary | null;
  live?: ListedSpend;
}

export interface Page<T> {
  items: T[];
  next: string | null;
}

export interface RunPage extends Page<RunItem> {
  damaged: string[];
}

export interface CheckRecord {
  check_id: string;
  outcome: string;
  detail: string;
  held_out?: boolean;
  /** True when the API shows no log of the check; it is never asked for. */
  output_withheld?: boolean;
}

export interface AttemptEvidence {
  model: string | null;
  effort: string | null;
  turns: number | null;
  requests: number | null;
  input_tokens: number | null;
  output_tokens: number | null;
  ledger_usd: string | null;
}

export interface ReviewFinding {
  file: string;
  line: number;
  end_line?: number | null;
  problem: string;
}

/** A review attempt: whose candidate it judged, who reviewed, and the verdict once it arrived. */
export interface AttemptReview {
  subject: string;
  candidate: string;
  reviewer_model?: string | null;
  worker_model?: string | null;
  verdict: { verdict: "approve" | "reject"; findings: ReviewFinding[] } | null;
}

export interface AttemptRecord {
  attempt_id: string;
  number: number;
  state: string;
  failure_category: string | null;
  detail: string;
  route_policy?: string;
  rung?: number;
  satisfied_earlier?: boolean;
  /** Set on a review attempt, which judges the candidate of the attempt it names. */
  review?: AttemptReview | null;
  checks: CheckRecord[];
  evidence?: AttemptEvidence | null;
  /** Set when the attempt's commit was kept, so `relay attempt open` can check it out. */
  bundle?: { name: string; size: number; sha256: string };
}

/** The attempt of an earlier run a task was accepted from without running. */
export interface TaskOrigin {
  run_id: string;
  task_id: string;
  attempt_id: string;
}

export interface TaskRecord {
  state: string;
  blocker: string;
  /** Set when the task was taken over from an earlier run. */
  carried?: TaskOrigin;
  /** The sub-task whose commit the task was accepted with, once a split task is joined. */
  joined_by?: string;
}

/** The accepted plan of a task that split: its sub-tasks in plan order, the last of which joins. */
export interface SplitSummary {
  summary: string;
  tasks: string[];
}

export interface CarriedTask {
  id: string;
  from_run: string;
  from_task: string;
  attempt: string;
  /** What the earlier run settled on the task; null when nothing or not known. */
  spent_usd: string | null;
}

export interface ReopenedTask {
  id: string;
  reason: string;
}

/** What the run's carry record says: sent only for a run that carries from an earlier one. */
export interface RunCarry {
  from_run: string;
  merge_untried: boolean;
  carried: CarriedTask[];
  reopened: ReopenedTask[];
}

export type BreakerFinding =
  "broke" | "special_cased" | "weakened_assertion" | "stub_passes" | "nothing_found";

export interface BreakerProbe {
  finding: BreakerFinding;
  /** Whether a break failed again when run a second time; null when it was not run again. */
  reproduced: boolean | null;
  exit_status: number | null;
  /** Null when the API held the model's text back. */
  command: string | null;
  /** Empty when the probe said nothing; null when the API held the model's text back. */
  detail: string | null;
}

/** What a model that tried to break the combined result found; advice, never a gate. */
export interface RunBreaker {
  ended: "finished" | "capped" | "unfinished";
  spent_usd: string | null;
  spent_up_to: boolean;
  probes: BreakerProbe[];
}

/** A task's rung and settled spend on each rung; the API sends it when the manifest has an escalation block. */
export interface TaskEscalation {
  rung: number;
  escalated: boolean;
  escalated_on_attempt: number | null;
  rung_0_usd: string;
  rung_1_usd: string;
}

/**
 * The escalation settings and pool of a run whose manifest has the block. The committed and free
 * figures are null when the pool's spend could not be read; free is never below zero.
 */
export interface RunEscalation {
  to: string;
  task_budget_usd: string;
  max_attempts: number;
  pool_usd: string;
  committed_usd: string | null;
  free_usd: string | null;
  over_committed: boolean;
  can_escalate: boolean;
}

/** One task's cost range from past runs, and its chance of passing when the owner asked for it. */
export interface TaskEstimate {
  id: string;
  history: number;
  low_usd: string | null;
  high_usd: string | null;
  budget_usd: string;
  pass_chance: number | null;
}

/** Who gave the chances of passing, and when. */
export interface EstimateSource {
  model: string;
  wording_version: string;
  asked_at: string;
}

/** What the run was submitted with as its estimate; the API sends it only when it shows pass chances. */
export interface RunEstimate {
  min_history: number;
  runs_read: number;
  as_of: string;
  advice: EstimateSource | null;
  advice_note: string | null;
  tasks: TaskEstimate[];
}

export interface RunTask {
  id: string;
  kind: string;
  depends_on: string[];
  environment: string;
  route_policy: string;
  model_budget_usd: string;
  checks: string[];
  /** Set on a change task, whose candidate a model reviews before it is accepted. */
  change?: boolean;
  record: TaskRecord | null;
  attempts: AttemptRecord[];
  escalation?: TaskEscalation;
  plan?: SplitSummary;
}

export interface Candidate {
  base_commit: string;
  head: string;
  integrated: { task_id: string; attempt_id: string }[];
  checks: CheckRecord[];
}

export interface RunDetail {
  run: RunRecord;
  tasks: RunTask[];
  candidate: Candidate | null;
  pull_request: string | null;
  /** Null when the run's manifest has no escalation block. */
  escalation: RunEscalation | null;
  /** Null when the run has none or the API does not show it. */
  estimate: RunEstimate | null;
  /** Null when the run carries nothing or the block was not understood. */
  carry: RunCarry | null;
  /** True when the run has a carry record the API could not read. */
  carry_damaged: boolean;
  /** Null when the run has no breaker record or the block was not understood. */
  breaker: RunBreaker | null;
  /** True when the run has a breaker record the API could not read. */
  breaker_damaged: boolean;
  publish_request: PublishRequest | null;
  control: RunControl | null;
  control_damaged: boolean;
  questions: Question[];
  damaged: DamagedQuestion[];
  hints: Hint[];
  /** Empty unless an attempt under way has said something. */
  live: LiveAttempt[];
}

/** What the worker last said about a task's running attempt. */
export interface LiveAttempt {
  task_id: string;
  attempt: number;
  step: "working" | "planning" | "reviewing";
  started_at: string;
  /** When the worker wrote this. */
  at: string;
  last_request_at: string | null;
  /** True while a model call is in flight. */
  calling: boolean;
  spent_usd: string;
  /** True when the worker has said nothing for longer than it should. */
  stale: boolean;
  /** Absent from an older worker, and until the first measure of an attempt that changes files. */
  diff?: LiveDiff;
  /** Newest first. Absent until the agent has done something, and from an older worker. */
  calls?: LiveCall[];
}

export interface LiveDiff {
  files: number;
  added: number;
  removed: number;
  /** The few files with the most changed lines. A binary file has no line counts. */
  paths: { path: string; added: number | null; removed: number | null }[];
}

export interface LiveCall {
  kind: string;
  text: string;
}

/** The fields of a run that the pause, resume and cancel controls read. */
export interface Controlled {
  run: { state: RunState };
  control: RunControl | null;
  control_damaged: boolean;
}

/** Run detail when a stored part of the run cannot be read. */
export interface DamagedRun {
  /** No run is stored as "damaged". Only the id is here when the record itself cannot be read. */
  run: { run_id: string; state: "damaged" } & Partial<Omit<RunRecord, "run_id" | "state">>;
  unreadable: {
    /** "records" are the run's task, attempt and other records. */
    part: "record" | "manifest" | "records";
    /** The state the record holds, or null when the record cannot be read. */
    state: RunState | null;
    cancel: boolean;
  };
  control: RunControl | null;
  control_damaged: boolean;
}

export type RunAnswer = RunDetail | DamagedRun;

export function isDamaged(answer: RunAnswer): answer is DamagedRun {
  return answer.run.state === "damaged";
}

export interface Hint {
  hint_id: string;
  run_id: string;
  task_id: string;
  text: string;
  given_by: { kind: string; id: string };
  given_at: string;
  delivered_to: string | null;
  delivered_at: string | null;
  version: number;
}

export interface RunEvent {
  event_id: string;
  at: string;
  actor: { kind: string; id: string };
  entity: "run" | "task" | "attempt";
  task_id: string | null;
  attempt_id: string | null;
  prior_state: string;
  new_state: string;
  rationale: string;
}

export interface Spend {
  settled_usd: string;
  held_usd: string;
  attempts: number;
}

export interface ModelSpend extends Spend {
  model: string;
}

export interface RunSpend extends Spend {
  run_id: string;
  project_id: string | null;
}

export interface Budget extends Spend {
  month: string;
  limit_usd: string | null;
  accepted: number;
  by_model: ModelSpend[];
  by_run: RunSpend[];
  unusable: number;
}

export interface PublishRequest {
  run_id: string;
  requested_by: { kind: string; id: string };
  requested_at: string;
  run_version: number;
  problem: string | null;
  attempted_at: string | null;
}

export interface PublishAnswer {
  run: RunRecord;
  publish_request: PublishRequest;
}

export type Wanted = "paused" | "running" | "cancelled";

export interface RunControl {
  run_id: string;
  wanted: Wanted;
  requested_by: { kind: string; id: string };
  requested_at: string;
  version: number;
  pending: boolean;
}

export interface StoreControl {
  paused: boolean;
  changed_by: { kind: string; id: string };
  changed_at: string;
  spans: [string, string | null][];
  version: number;
}

/** The held-out tests or output lines of a stuck question, by failing check. */
export type HeldOut = Record<string, string[]>;

export interface Question {
  question_id: string;
  run_id: string;
  task_id: string;
  attempt_id: string;
  kind: string;
  text: string;
  choices: string[];
  asked_by: string;
  asked_at: string;
  state: "pending" | "answered";
  answer: string | null;
  answered_by: { kind: string; id: string } | null;
  answered_at: string | null;
  version: number;
  /** Set only on a question that takes a default answer if the owner does not reply. */
  default_choice?: string;
  default_at?: string;
}

export interface DamagedQuestion {
  run_id: string;
  question_id: string;
}

export interface WaitingQuestion {
  question: Question;
  run: { run_id: string; project_id: string; state: string };
}

export interface QuestionPage extends Page<WaitingQuestion> {
  damaged: DamagedQuestion[];
}

export interface AnswerResult {
  question: Question;
  drops: boolean;
}

export type WorkerState = "starting" | "working" | "asleep" | "silent" | "none";
export type SleepReason = "idle" | "month" | "owner" | "damaged";

export interface WorkerAlert {
  kind: string;
  at: string;
}

export interface RunningSlot {
  run_id: string;
  task_id?: string;
  step: string;
  started_at: string;
  limit_seconds: number;
}

export interface SlotWait {
  run_id: string;
  task_id?: string;
  reason: string;
  since: string;
}

export interface WorkerStatus {
  state: WorkerState;
  since: string | null;
  step: string | null;
  wake_at: string | null;
  reason: SleepReason | null;
  last_seen: string | null;
  /** Only a starting worker has it; an older API leaves it out. */
  late?: boolean;
  alert: WorkerAlert | null;
  /** The steps running in slots and the runs waiting for one; an older API leaves them out. */
  slots?: RunningSlot[];
  waiting?: SlotWait[];
}
