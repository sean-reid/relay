import { ApiError, type Api } from "../api/client.ts";
import type { AttemptRecord, CheckRecord } from "../api/types.ts";
import { h, type Child } from "../dom.ts";

export const TAIL_LINES = 200;
export const EMPTY_LINE = "This check wrote no output.";
export const MISSING_LINE = "The output for this attempt wasn't kept.";

type Loaded =
  | { kind: "loading" }
  | { kind: "ready"; lines: string[] }
  | { kind: "missing" }
  | { kind: "error"; error: unknown };

interface Entry {
  open: boolean;
  loaded: Loaded;
  all: boolean;
  /** Where the block was scrolled to; a null top is the bottom, where a failure is told. */
  top: number | null;
  left: number;
  block: HTMLElement | null;
}

export interface CheckLogHooks {
  api: Pick<Api, "checkLog">;
  runId: string;
  signal: AbortSignal;
  render: () => void;
  /** Names the control the next render focuses, for one that is gone from it. */
  focus: (key: string) => void;
  say: (text: string) => void;
  signIn: () => void;
}

export interface CheckLogs {
  /** The list items for the failed checks of a rejected attempt. */
  lines(taskId: string, attempt: AttemptRecord): Child[];
  /** Puts each block just drawn back where it was scrolled to. */
  restore(): void;
}

function split(text: string): string[] {
  if (text.trim() === "") return [];
  return text.replace(/\r?\n$/, "").split("\n");
}

export function checkLogs(hooks: CheckLogHooks): CheckLogs {
  const entries = new Map<string, Entry>();

  const load = async (
    entry: Entry,
    taskId: string,
    number: number,
    checkId: string,
  ): Promise<void> => {
    entry.loaded = { kind: "loading" };
    hooks.render();
    try {
      const text = await hooks.api.checkLog(hooks.runId, taskId, number, checkId, hooks.signal);
      entry.loaded = { kind: "ready", lines: split(text) };
      hooks.say(`The output of ${checkId} is loaded.`);
    } catch (error) {
      if (hooks.signal.aborted) return;
      if (error instanceof ApiError && error.kind === "not_found") {
        entry.loaded = { kind: "missing" };
        hooks.say(MISSING_LINE);
      } else {
        entry.loaded = { kind: "error", error };
        hooks.say(`The output of ${checkId} could not be loaded.`);
      }
    }
    hooks.render();
  };

  const output = (entry: Entry, key: string, checkId: string, again: () => void): Child[] => {
    const { loaded } = entry;
    switch (loaded.kind) {
      case "loading":
        return [h("p", { class: "m" }, "Loading output")];
      case "missing":
        return [h("p", { class: "m" }, MISSING_LINE)];
      case "error": {
        const refused = loaded.error instanceof ApiError && loaded.error.kind === "unauthorized";
        const why = loaded.error instanceof Error ? ` ${loaded.error.message}` : "";
        return [
          h("p", { class: "m", role: "alert" }, `The output could not be loaded.${why}`),
          h(
            "button",
            {
              class: "btn quiet",
              type: "button",
              "data-key": `log-retry:${key}`,
              onclick: refused
                ? hooks.signIn
                : () => {
                    hooks.focus(`log:${key}`);
                    again();
                  },
            },
            refused ? "Sign in" : "Try again",
          ),
        ];
      }
      case "ready": {
        const { lines } = loaded;
        if (lines.length === 0) return [h("p", { class: "m" }, EMPTY_LINE)];
        const more = lines.length > TAIL_LINES;
        const block = h("pre", {
          class: "mono log",
          tabindex: "0",
          "aria-label": `Output of ${checkId}`,
          "data-key": `log-text:${key}`,
          onscroll: () => {
            entry.top = block.scrollTop;
            entry.left = block.scrollLeft;
          },
        });
        block.textContent = (entry.all ? lines : lines.slice(-TAIL_LINES)).join("\n");
        entry.block = block;
        return [
          more &&
            h(
              "p",
              { class: "m" },
              entry.all
                ? `All ${lines.length} lines`
                : `Last ${TAIL_LINES} of ${lines.length} lines`,
            ),
          more &&
            !entry.all &&
            h(
              "button",
              {
                class: "btn quiet",
                type: "button",
                "data-key": `log-all:${key}`,
                onclick: () => {
                  entry.all = true;
                  entry.top = 0;
                  hooks.focus(`log-text:${key}`);
                  hooks.render();
                },
              },
              "Show all",
            ),
          block,
        ];
      }
    }
  };

  const item = (taskId: string, number: number, check: CheckRecord): HTMLElement => {
    const key = `${taskId}:${number}:${check.check_id}`;
    const entry = entries.get(key);
    const open = entry?.open === true;
    const fetchInto = (into: Entry): void => {
      void load(into, taskId, number, check.check_id);
    };
    const toggle = (): void => {
      const found = entries.get(key) ?? {
        open: false,
        loaded: { kind: "loading" },
        all: false,
        top: null,
        left: 0,
        block: null,
      };
      const first = !entries.has(key);
      entries.set(key, found);
      found.open = !found.open;
      if (found.open && (first || found.loaded.kind === "error")) fetchInto(found);
      else hooks.render();
    };
    const words = open ? "Hide output" : "Show output";
    return h(
      "li",
      { class: "check-log" },
      h(
        "div",
        { class: "check-log-head" },
        h("span", {}, `${check.check_id} failed`),
        h(
          "button",
          {
            class: "btn quiet",
            type: "button",
            "aria-expanded": String(open),
            "aria-label": `${words} of ${check.check_id}, attempt ${number} of ${taskId}`,
            "data-key": `log:${key}`,
            onclick: toggle,
          },
          words,
        ),
      ),
      ...(open
        ? output(entry, key, check.check_id, () => {
            fetchInto(entry);
          })
        : []),
    );
  };

  return {
    lines(taskId, attempt) {
      if (attempt.state !== "rejected") return [];
      return attempt.checks
        .filter(
          (check) =>
            check.outcome === "failed" && check.held_out !== true && check.output_withheld !== true,
        )
        .map((check) => item(taskId, attempt.number, check));
    },
    restore() {
      for (const entry of entries.values()) {
        const block = entry.block;
        if (block?.isConnected !== true) continue;
        block.scrollTop = entry.top ?? block.scrollHeight;
        block.scrollLeft = entry.left;
      }
    },
  };
}
