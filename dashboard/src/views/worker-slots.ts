import { h } from "../dom.ts";
import { shortId } from "../format.ts";
import { runPath } from "../router.ts";
import type { SlotRow } from "../worker/slots.ts";

export interface WorkerSlots {
  el: HTMLElement;
  /** Lists the rows, or nothing for none. Rows that have not changed are left alone. */
  show: (rows: SlotRow[]) => void;
}

/** What the worker has in its slots, one linked row for each run, under the worker's line. */
export function workerSlots(): WorkerSlots {
  const el = h("div", { class: "worker-slots" });
  let shown = "";
  return {
    el,
    show(rows) {
      const key = rows.map((row) => `${row.runId}|${row.tone}|${row.text}`).join("\n");
      if (key === shown) return;
      shown = key;
      el.replaceChildren(
        ...(rows.length === 0
          ? []
          : [
              h(
                "ul",
                { class: "slot-list", "aria-label": "Runs in the worker's slots" },
                ...rows.map((row) =>
                  h(
                    "li",
                    {},
                    h(
                      "a",
                      {
                        class: `slot ${row.tone}${row.waiting ? " waits" : ""}`,
                        href: runPath(row.runId),
                        "data-link": true,
                      },
                      h("span", { class: "t" }, shortId(row.runId)),
                      h("span", { class: "m" }, row.text),
                    ),
                  ),
                ),
              ),
            ]),
      );
    },
  };
}
