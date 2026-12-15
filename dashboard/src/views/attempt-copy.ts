import type { AttemptRecord } from "../api/types.ts";
import { h } from "../dom.ts";

const SHOWN_MS = 2000;
const SAFE = /^[\w.@%+=:,/-]+$/;

let copied: string | null = null;
let timer: ReturnType<typeof setTimeout> | undefined;

function quote(word: string): string {
  return SAFE.test(word) ? word : `'${word.replaceAll("'", "'\\''")}'`;
}

/** The command that checks out an attempt of a run on the owner's machine. */
export function openCommand(runId: string, taskId: string, attempt: AttemptRecord): string {
  return `agentctl attempt open ${quote(runId)} ${quote(taskId)} ${attempt.number}`;
}

/** A button that copies the open command of an attempt, or null when no bundle of it was kept. */
export function copyOpenButton(
  runId: string,
  taskId: string,
  attempt: AttemptRecord,
): HTMLElement | null {
  if (attempt.bundle === undefined) return null;
  const copy = async (): Promise<void> => {
    await navigator.clipboard.writeText(openCommand(runId, taskId, attempt));
  };
  const key = `${runId}:${taskId}:${attempt.number}`;
  const button = h(
    "button",
    {
      class: "btn quiet",
      type: "button",
      "data-key": `copy:${taskId}:${attempt.number}`,
      "aria-label": `Copy the command that opens attempt ${attempt.number} of ${taskId}`,
    },
    copied === key ? "Copied" : "Copy command",
  );
  const status = h("span", { class: "sr-only", role: "status" }, copied === key ? "Copied" : "");
  button.addEventListener("click", () => {
    void copy().then(
      () => {
        copied = key;
        button.textContent = "Copied";
        status.textContent = "Copied";
        clearTimeout(timer);
        timer = setTimeout(() => {
          copied = null;
          button.textContent = "Copy command";
          status.textContent = "";
        }, SHOWN_MS);
      },
      () => {
        button.textContent = "Could not copy";
        status.textContent = "Could not copy the command";
      },
    );
  });
  return h("li", { class: "copy-open" }, button, status);
}
