import { h } from "../dom.ts";

export interface Clamped {
  el: HTMLElement;
  /** Looks again at whether the text fits; the owner's choice to expand or collapse is kept. */
  measure(): void;
}

/** A question's text cut to about 12 lines with a button to show all of it, when it does not fit. */
export function clampedText(id: string, key: string, title: string, text: string): Clamped {
  let expanded = false;
  let overflows = false;
  const body = h("p", { class: "q-text clamp", id }, text);
  const toggle = h(
    "button",
    {
      class: "btn quiet toggle",
      type: "button",
      "aria-controls": id,
      "aria-expanded": "false",
      "aria-label": `Show all for ${title}`,
      "data-key": `toggle:${key}`,
      onclick: () => {
        expanded = !expanded;
        apply();
      },
    },
    "Show all",
  );
  toggle.hidden = true;

  function apply(): void {
    body.classList.toggle("clamp", !expanded);
    toggle.hidden = !overflows && !expanded;
    const words = expanded ? "Show less" : "Show all";
    toggle.textContent = words;
    toggle.setAttribute("aria-label", `${words} for ${title}`);
    toggle.setAttribute("aria-expanded", String(expanded));
  }

  const measure = (): void => {
    if (!expanded) {
      const cut = body.scrollHeight - body.clientHeight > 1;
      if (cut === overflows) return;
      overflows = cut;
      apply();
    }
  };

  const el = h("div", { class: "prose" }, body, toggle);
  if (typeof ResizeObserver === "function") {
    new ResizeObserver(() => {
      measure();
    }).observe(body);
  }
  return { el, measure };
}

/** The error notice sits inside a card whose heading is an h2, so its own heading is an h3. */
export function lowerHeading(notice: HTMLElement): void {
  const title = notice.querySelector("h2");
  if (title === null) return;
  const lower = h("h3", { class: title.className }, title.textContent);
  title.replaceWith(lower);
}
