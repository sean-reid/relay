import { h } from "../dom.ts";
import type { WorkerLine } from "../worker/line.ts";

export interface WorkerNote {
  el: HTMLElement;
  /** Shows the line, or nothing for null. A line that has not changed is left alone, so
   * assistive technology does not read it again. */
  show: (line: WorkerLine | null) => void;
}

/** The status line under the store bar. Its live region is always in the page, and empty it takes no room. */
export function workerNote(): WorkerNote {
  const el = h("div", { class: "worker-line", role: "status", "aria-live": "polite" });
  let shown: string | null = null;
  return {
    el,
    show(line) {
      const key = line === null ? null : `${line.tone}|${line.text}`;
      if (key === shown) return;
      shown = key;
      if (line === null) el.replaceChildren();
      else el.replaceChildren(h("p", { class: `worker-note ${line.tone}` }, line.text));
    },
  };
}
