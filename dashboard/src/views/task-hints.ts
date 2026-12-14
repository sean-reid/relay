import type { Hint, RunTask } from "../api/types.ts";
import { h } from "../dom.ts";
import { formatClock } from "../format.ts";
import {
  canSend,
  countLine,
  deliveryLine,
  HINT_NOTE,
  refusalOf,
  verdict,
  type HintDraft,
} from "../hints/state.ts";
import { answeredBy } from "./question-history.ts";
import { errorNotice } from "./states.ts";

export interface HintHooks {
  change: (taskId: string, text: string) => void;
  send: (taskId: string) => void;
  signIn: () => void;
}

function given(hint: Hint, open: boolean, now: number): HTMLElement {
  return h(
    "li",
    { class: "asked", "data-key": `hint:${hint.hint_id}` },
    h("p", { class: "m" }, `${answeredBy(hint.given_by)} · ${formatClock(hint.given_at, now)}`),
    h("p", { class: "q-text" }, hint.text),
    h(
      "p",
      { class: "m", "data-key": `hint-delivery:${hint.hint_id}` },
      deliveryLine(hint, open, now),
    ),
  );
}

function form(task: RunTask, draft: HintDraft, hooks: HintHooks): HTMLElement {
  const id = `hint-${task.id}`;
  const line = countLine(draft.text);
  const refused = refusalOf(draft.error);
  const field = h("textarea", {
    id: `${id}-text`,
    class: "field",
    rows: 3,
    autocomplete: "off",
    "aria-describedby": `${id}-note`,
    "aria-invalid": String(verdict(draft.text) === "long"),
    "data-key": `hint-text:${task.id}`,
    oninput: (event) => {
      hooks.change(task.id, (event.target as HTMLTextAreaElement).value);
    },
  });
  field.value = draft.text;
  field.readOnly = draft.sending;
  const send = h(
    "button",
    {
      class: "btn primary wide",
      type: "button",
      "data-key": `hint-send:${task.id}`,
      "aria-busy": draft.sending ? "true" : undefined,
      onclick: () => {
        if (!draft.sending && canSend(draft.text)) hooks.send(task.id);
      },
    },
    draft.sending ? "Sending" : "Send hint",
  );
  send.disabled = !draft.sending && !canSend(draft.text);
  return h(
    "div",
    { class: "answer", "data-key": `hint-form:${task.id}` },
    h("label", { class: "label", for: field.id }, `Tell ${task.id} something`),
    field,
    h("p", { class: "m", id: `${id}-note` }, HINT_NOTE),
    line !== null && h("p", { class: "m", "data-key": `hint-count:${task.id}` }, line),
    draft.error !== null &&
      (refused !== null
        ? h("p", { class: "warning", role: "alert", "data-key": `hint-error:${task.id}` }, refused)
        : errorNotice(draft.error, {
            retry: () => {
              hooks.send(task.id);
            },
            signIn: hooks.signIn,
          })),
    send,
  );
}

/** A task's hints with whether each was delivered, and the box that gives it another while it takes them. */
export function taskHints(
  task: RunTask,
  hints: readonly Hint[],
  open: boolean,
  draft: HintDraft,
  now: number,
  hooks: HintHooks,
): HTMLElement | null {
  if (hints.length === 0 && !open) return null;
  return h(
    "section",
    { class: "hints", "aria-label": `Hints for ${task.id}`, "data-key": `hints:${task.id}` },
    hints.length > 0 && h("ul", { class: "asks" }, ...hints.map((hint) => given(hint, open, now))),
    open && form(task, draft, hooks),
  );
}
