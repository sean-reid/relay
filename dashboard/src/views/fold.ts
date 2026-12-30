import { h, type Child } from "../dom.ts";

export type Fold = (key: string, of: string, ...children: Child[]) => HTMLElement;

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
      h("summary", { "data-key": `fold:${key}`, "aria-label": `Details of ${of}` }, "Details"),
      ...children,
    );
}
