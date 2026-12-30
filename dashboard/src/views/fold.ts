import { h, type Child } from "../dom.ts";

/** `of` names the task for assistive technology; null is the run's own section. */
export type Fold = (key: string, of: string | null, ...children: Child[]) => HTMLElement;

/** Collapsed "Details" sections that stay as the reader left them when the page is redrawn. */
export function folds(): Fold {
  const open = new Set<string>();
  return (key, of, ...children) =>
    h(
      "details",
      {
        class: "fold",
        open: open.has(key),
        ontoggle: (event) => {
          if ((event.target as HTMLDetailsElement).open) open.add(key);
          else open.delete(key);
        },
      },
      h(
        "summary",
        { "data-key": `fold:${key}`, "aria-label": of === null ? undefined : `Details of ${of}` },
        of === null ? "Run details" : "Details",
      ),
      ...children,
    );
}
