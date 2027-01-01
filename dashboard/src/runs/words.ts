/** Each term the run page doesn't use outside Details, and the words it says instead. */
export const VOCABULARY: Readonly<Record<string, string>> = {
  "gross ceiling": "budget",
  ceiling: "budget",
  "escalation pool": "money set aside for stronger models",
  escalated: "moved to a stronger model",
  escalation: "move to a stronger model",
  committed: "used or reserved",
  "held by running work": "reserved for work in progress",
  candidate: "combined change",
  head: "latest commit",
  integrated: "added",
  breaker: "tried to break it",
  probe: "try",
  probes: "tries",
  "route policy": "model",
  tier: "model",
  carried: "reused",
  "carry record": "notes on what was reused",
  reopened: "run again",
  evidence: "record of what was done",
  controller: "relay",
  loop: "relay",
  manifest: "handoff",
  pending: "waiting",
  rejected: "did not pass",
  fenced: "set aside",
  timed_out: "ran out of time",
  not_run: "not run",
  inconclusive: "unclear",
  environment_error: "could not run",
};

/** Model tier names such as standard-code@1, which only Details shows. */
export const TIER_NAME = /[a-z][a-z-]*@\d+/;

function word(words: Readonly<Record<string, string>>, value: string): string {
  return words[value] ?? value.replaceAll("_", " ");
}

export function taskWord(state: string): string {
  return word({ pending: "waiting", ready: "waiting" }, state);
}

export function attemptWord(state: string): string {
  return word(
    {
      claimed: "starting",
      running: "working",
      submitted: "being checked",
      rejected: "did not pass",
      fenced: "set aside",
      timed_out: "ran out of time",
    },
    state,
  );
}

export function stepWord(step: string): string {
  return word(
    { working: "Working", planning: "Planning the split", reviewing: "Reviewing the change" },
    step,
  );
}

const counted = (n: number, one: string): string => `${n} ${one}${n === 1 ? "" : "s"}`;

/** A running task's diffstat, as the line under its status. */
export function changedWords(files: number, added: number, removed: number): string {
  if (files === 0) return "No files changed yet";
  return `${counted(files, "file")} changed, +${added} −${removed}`;
}

export function pathWords(path: string, added: number | null, removed: number | null): string {
  return added === null || removed === null ? `${path}, binary` : `${path} +${added} −${removed}`;
}

/** What stands in a row until the worker has something for it. */
export const NOT_COUNTED = "Changes not counted yet";
export const NO_ACTION = "No action yet";
export const NOTHING_MORE = "Nothing more yet.";

/** The fold that holds the files and the earlier calls. */
export function moreWords(task: string): { summary: string; label: string } {
  return { summary: "More", label: `More about what ${task} is doing` };
}

/** What is said of a task whose worker has gone quiet. */
export function lastHeard(line: string): string {
  return `Last heard: ${line}`;
}

export function checkWord(outcome: string): string {
  return word({ inconclusive: "unclear", environment_error: "could not run" }, outcome);
}
