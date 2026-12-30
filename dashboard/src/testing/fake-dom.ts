import { vi } from "vitest";

type Listener = () => void;

/** Just enough of a DOM tree for the views' own helpers to build, swap and search. */
export class FakeNode {
  children: FakeNode[] = [];
  attributes: Record<string, string> = {};
  listeners: Record<string, Listener> = {};
  dataset: Record<string, string> = {};
  tabIndex = 0;
  hidden = false;
  className = "";
  value = "";
  parent: FakeNode | null = null;
  tag: string;
  text: string;

  constructor(tag: string, text = "") {
    this.tag = tag;
    this.text = text;
  }

  get childNodes(): FakeNode[] {
    return this.children;
  }

  get classList(): { add: (name: string) => void; toggle: (name: string, on: boolean) => void } {
    return { add: () => {}, toggle: () => {} };
  }

  get textContent(): string {
    return this.text + this.children.map((child) => child.textContent).join("");
  }

  set textContent(value: string) {
    this.children = [];
    this.text = value;
  }

  get innerHTML(): string {
    const attrs = Object.entries(this.attributes).map(([name, value]) => ` ${name}="${value}"`);
    const inner = this.text + this.children.map((child) => child.innerHTML).join("");
    return this.tag === "#text"
      ? this.text
      : `<${this.tag}${attrs.join("")}>${inner}</${this.tag}>`;
  }

  appendChild(child: FakeNode): FakeNode {
    child.parent = this;
    this.children.push(child);
    return child;
  }

  append(...nodes: FakeNode[]): void {
    for (const node of nodes) this.appendChild(node);
  }

  replaceChildren(...nodes: FakeNode[]): void {
    this.children = [];
    this.append(...nodes);
  }

  setAttribute(name: string, value: string): void {
    this.attributes[name] = value;
    if (name === "data-key") this.dataset["key"] = value;
    if (name === "class") this.className = value;
  }

  getAttribute(name: string): string | null {
    return this.attributes[name] ?? null;
  }

  removeAttribute(name: string): void {
    this.attributes = Object.fromEntries(
      Object.entries(this.attributes).filter(([have]) => have !== name),
    );
  }

  addEventListener(name: string, listener: Listener): void {
    this.listeners[name] = listener;
  }

  contains(other: FakeNode | null): boolean {
    return other === this || this.children.some((child) => child.contains(other));
  }

  find(predicate: (node: FakeNode) => boolean): FakeNode | null {
    if (predicate(this)) return this;
    for (const child of this.children) {
      const found = child.find(predicate);
      if (found !== null) return found;
    }
    return null;
  }

  querySelector(selector: string): FakeNode | null {
    const key = /^\[data-key="(.*)"\]$/.exec(selector)?.[1];
    return this.find((node) => node.attributes["data-key"] === key);
  }

  closest(): FakeNode | null {
    return null;
  }

  focus(): void {
    page.active = this;
  }

  click(): void {
    this.listeners["click"]?.();
  }
}

export const page: { active: FakeNode | null } = { active: null };

/** Makes `Node`, `HTMLElement`, `document` and `CSS` the fake tree's, until `vi.unstubAllGlobals()`. */
export function stubDom(): void {
  page.active = null;
  vi.stubGlobal("Node", FakeNode);
  vi.stubGlobal("HTMLElement", FakeNode);
  vi.stubGlobal("CSS", { escape: (value: string) => value });
  vi.stubGlobal("document", {
    createElement: (tag: string) => new FakeNode(tag),
    createTextNode: (text: string) => new FakeNode("#text", text),
    get activeElement() {
      return page.active;
    },
  });
}
