import type { Ctx } from "../ctx.ts";
import { h } from "../dom.ts";
import type { Tone } from "../runs/group.ts";

export interface Header {
  el: HTMLElement;
  sub: HTMLElement;
  title: HTMLElement;
}

export function pageHeader(ctx: Ctx, title: string, sub: string, back = false): Header {
  const titleEl = h("h1", {}, title);
  const subEl = h("p", { class: "sub" }, sub);
  const el = h(
    "header",
    { class: "page-header" },
    h(
      "div",
      { class: "page-title" },
      back && h("a", { class: "back", href: "/", "data-link": true }, "‹ Runs"),
      titleEl,
      subEl,
    ),
    !back &&
      h(
        "button",
        { class: "btn quiet", type: "button", onclick: () => void ctx.session.signOut() },
        "Sign out",
      ),
  );
  return { el, sub: subEl, title: titleEl };
}

export function pill(label: string, tone: Tone): HTMLElement {
  return h(
    "span",
    { class: `pill tone-${tone}` },
    h("span", { class: "dot", "aria-hidden": "true" }),
    label,
  );
}

export function unavailable(ctx: Ctx, title: string, message: string): HTMLElement {
  return h(
    "div",
    { class: "screen" },
    pageHeader(ctx, title, "").el,
    h("section", { class: "notice" }, h("p", { class: "lead" }, message)),
  );
}
