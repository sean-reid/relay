import { h, type Child } from "../dom.ts";

/** A fold with words of its own in place of "Details". */
export interface FoldWords {
  summary: string;
  label: string;
}

/** `of` names the task for assistive technology; null is the run's own section. */
export type Fold = (
  key: string,
  of: string | FoldWords | null,
  ...children: Child[]
) => HTMLElement;

function words(of: string | FoldWords | null): { summary: string; label: string | undefined } {
  if (of === null) return { summary: "Run details", label: undefined };
  return typeof of === "string" ? { summary: "Details", label: `Details of ${of}` } : of;
}

/** Collapsed "Details" sections that stay as the reader left them when the page is redrawn. */
export function folds(): Fold {
  const open = new Set<string>();
  return (key, of, ...children) => {
    const { summary, label } = words(of);
    return h(
      "details",
      {
        class: "fold",
        open: open.has(key),
        ontoggle: (event) => {
          if ((event.target as HTMLDetailsElement).open) open.add(key);
          else open.delete(key);
        },
      },
      h("summary", { "data-key": `fold:${key}`, "aria-label": label }, summary),
      ...children,
    );
  };
}
