export type Child = Node | string | number | null | false | undefined;
type Value = string | number | boolean | undefined | ((event: Event) => void);
export type Props = Record<string, Value>;

export interface Screen {
  el: HTMLElement;
  dispose(): void;
}

export function h<K extends keyof HTMLElementTagNameMap>(
  tag: K,
  props: Props = {},
  ...children: Child[]
): HTMLElementTagNameMap[K] {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value === undefined || value === false) continue;
    if (typeof value === "function") el.addEventListener(key.slice(2), value);
    else if (value === true) el.setAttribute(key, "");
    else el.setAttribute(key, String(value));
  }
  append(el, children);
  return el;
}

export function append(parent: Node, children: Child[]): void {
  for (const child of children) {
    if (child === null || child === false || child === undefined) continue;
    parent.appendChild(child instanceof Node ? child : document.createTextNode(String(child)));
  }
}

export function replace(parent: Element, ...children: Child[]): void {
  parent.replaceChildren();
  append(parent, children);
}

/** Replaces the children only when their markup differs, keeping focus on the element with the same data-key. */
export function swap(container: HTMLElement, ...children: Child[]): boolean {
  const next = h("div", {}, ...children);
  if (next.innerHTML === container.innerHTML) return false;
  const active = document.activeElement;
  const key =
    active instanceof HTMLElement && container.contains(active)
      ? active.closest<HTMLElement>("[data-key]")?.dataset["key"]
      : undefined;
  container.replaceChildren(...next.childNodes);
  if (key !== undefined) {
    container.querySelector<HTMLElement>(`[data-key="${CSS.escape(key)}"]`)?.focus({
      preventScroll: true,
    });
  }
  return true;
}

const SVG = "http://www.w3.org/2000/svg";

export function icon(paths: string[]): SVGSVGElement {
  const svg = document.createElementNS(SVG, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  svg.setAttribute("focusable", "false");
  for (const d of paths) {
    const path = document.createElementNS(SVG, "path");
    path.setAttribute("d", d);
    svg.appendChild(path);
  }
  return svg;
}
