import type { HeldOut, WaitingQuestion } from "../api/types.ts";
import { h } from "../dom.ts";
import { relativeTime, shortId } from "../format.ts";
import { listOptions, withLiftedOptions } from "../questions/options.ts";
import { runPath } from "../router.ts";
import { swallowRepeat } from "../publish/state.ts";
import {
  CANCEL_WARNING,
  cancelsRun,
  canSend,
  countLine,
  defaultLine,
  dropsTask,
  dropWarning,
  kindLabel,
  questionAnchor,
  questionKey,
  sentLine,
  typedAnswer,
  verdict,
  type CardState,
} from "../questions/state.ts";
import { pill } from "./chrome.ts";
import { clampedText, lowerHeading, type Clamped } from "./clamp.ts";
import { errorNotice } from "./states.ts";

export interface CardHooks {
  send: () => void;
  signIn: () => void;
  held?: () => Promise<HeldOut>;
}

export interface QuestionCard {
  el: HTMLElement;
  key: string;
  version: number;
  runId: string;
  questionId: string;
  text(): string;
  cancels(): boolean;
  update(item: WaitingQuestion, now: number): void;
  setState(state: CardState): void;
}

/** One waiting question and the form that answers it. The form is built once and kept across polls. */
export function questionCard(item: WaitingQuestion, now: number, hooks: CardHooks): QuestionCard {
  const { run } = item;
  const question = withLiftedOptions(item.question);
  const key = questionKey(question);
  const id = questionAnchor(question);
  const asked = h("span", {}, "");
  const title = `${run.project_id} \u00b7 ${question.task_id}`;
  const meta = h(
    "p",
    { class: "m" },
    "run ",
    h("a", { href: runPath(run.run_id), "data-link": true }, shortId(run.run_id)),
    " · asked ",
    asked,
  );

  const listed = listOptions(question);
  const proseFor = (suffix: string, text: string): Clamped =>
    clampedText(`${id}-${suffix}`, `${key}:${suffix}`, title, text);
  const prose = proseFor("q", listed === null ? question.text : listed.lead);
  const trailing = listed !== null && listed.after !== "" ? proseFor("after", listed.after) : null;
  const takes =
    question.default_choice !== undefined && question.default_at !== undefined
      ? h("p", { class: "m", "data-key": `default:${key}` }, "")
      : null;
  const area = h("div", { class: "answer", "data-key": `area:${key}` });
  const field = h("textarea", {
    id: `${id}-text`,
    class: "field",
    rows: 4,
    autocomplete: "off",
    "aria-labelledby": `${id}-label ${id}-title`,
    "data-key": `text:${key}`,
  });
  const count = h("p", { class: "m", id: `${id}-count` });
  const warning = h("p", { class: "warning", id: `${id}-warning` });
  const slot = h("div", { class: "slot" });
  const send = h(
    "button",
    {
      class: "btn primary wide",
      type: "button",
      "data-key": `send:${key}`,
      onclick: () => {
        if (send.getAttribute("aria-disabled") !== "true") hooks.send();
      },
      onkeydown: (event) => {
        swallowRepeat(event as KeyboardEvent);
      },
    },
    "Send",
  );
  let state: CardState = { kind: "open" };

  const refresh = (): void => {
    const text = field.value;
    const line = countLine(text);
    count.textContent = line ?? "";
    count.hidden = line === null;
    const cancels = cancelsRun(question, typedAnswer(text));
    const drops = cancels || dropsTask(question, typedAnswer(text));
    warning.textContent = cancels ? CANCEL_WARNING : drops ? dropWarning(question.task_id) : "";
    warning.hidden = !drops;
    field.setAttribute("aria-invalid", String(verdict(text) === "long"));
    const busy = state.kind === "sending";
    send.disabled = !busy && !canSend(text);
    send.textContent = busy ? "Sending" : "Send";
    if (busy) {
      send.setAttribute("aria-disabled", "true");
      send.setAttribute("aria-busy", "true");
    } else {
      send.removeAttribute("aria-disabled");
      send.removeAttribute("aria-busy");
    }
    field.readOnly = busy;
    const described = [line === null ? null : count.id, drops ? warning.id : null].filter(
      (value): value is string => value !== null,
    );
    if (described.length > 0) send.setAttribute("aria-describedby", described.join(" "));
    else send.removeAttribute("aria-describedby");
  };

  field.addEventListener("input", refresh);
  const choose = (text: string): void => {
    if (state.kind === "sending") return;
    field.value = text;
    refresh();
    send.focus({ preventScroll: true });
  };
  const choiceButton = (text: string, index: number, describedBy?: string): HTMLElement =>
    h(
      "button",
      {
        class:
          cancelsRun(question, text) || dropsTask(question, text)
            ? "btn choice danger"
            : "btn choice",
        type: "button",
        "data-key": `choice:${key}:${index}`,
        "aria-describedby": describedBy,
        onclick: () => {
          choose(text);
        },
        onkeydown: (event) => {
          swallowRepeat(event as KeyboardEvent);
        },
      },
      text,
    );
  const choiceRow = (text: string, index: number): HTMLElement => {
    const note = listed?.notes[index];
    if (note === undefined || note === "") return choiceButton(text, index);
    const noteId = `${id}-note-${index}`;
    return h(
      "div",
      { class: "option" },
      choiceButton(text, index, noteId),
      h("p", { class: "q-text note", id: noteId }, note),
    );
  };
  const choices =
    question.choices.length > 0 &&
    h(
      "div",
      { class: "choices", role: "group", "aria-label": `Choices for ${title}` },
      ...question.choices.map(choiceRow),
    );
  const form: (HTMLElement | false)[] = [
    choices,
    trailing !== null && trailing.el,
    h("label", { class: "label", id: `${id}-label`, for: field.id }, "Your answer"),
    field,
    count,
    warning,
    slot,
    send,
  ];
  const mount = (): void => {
    area.replaceChildren(...form.filter((part): part is HTMLElement => part !== false));
  };
  mount();

  const failing = h("div", { class: "held", "data-key": `held:${key}` });
  failing.hidden = true;
  if (question.kind === "stuck" && hooks.held !== undefined) {
    hooks.held().then(
      (found) => {
        const parts = Object.entries(found).flatMap(([check, lines]) => [
          h("p", { class: "m" }, `Held-out check ${check}`),
          h("pre", { class: "q-text" }, lines.join("\n")),
        ]);
        failing.replaceChildren(...parts);
        failing.hidden = parts.length === 0;
      },
      () => undefined,
    );
  }

  const el = h(
    "article",
    {
      class: "card question",
      id,
      tabindex: "-1",
      "aria-labelledby": `${id}-title`,
      "data-key": `card:${key}`,
    },
    h(
      "div",
      { class: "row" },
      h("h2", { class: "t", id: `${id}-title` }, title),
      pill(kindLabel(question.kind), "warn"),
    ),
    meta,
    ...(listed !== null && listed.lead === "" ? [] : [prose.el]),
    failing,
    ...(takes === null ? [] : [takes]),
    area,
  );

  const card: QuestionCard = {
    el,
    key,
    version: question.version,
    runId: question.run_id,
    questionId: question.question_id,
    text: () => typedAnswer(field.value),
    cancels: () => cancelsRun(question, typedAnswer(field.value)),
    update(next, at) {
      card.version = next.question.version;
      prose.measure();
      trailing?.measure();
      const when = relativeTime(next.question.asked_at, at);
      if (asked.textContent !== when) asked.textContent = when;
      const q = next.question;
      if (takes !== null && q.default_choice !== undefined && q.default_at !== undefined) {
        takes.textContent = defaultLine(q.default_choice, q.default_at, at);
      }
    },
    setState(next) {
      const before = state;
      state = next;
      slot.replaceChildren();
      if (next.kind === "sent") {
        const done = h(
          "div",
          { class: "sent", tabindex: "-1", "data-key": `sent:${key}` },
          h("p", { class: "t" }, sentLine(next.drops, next.cancels)),
          h("p", { class: "m" }, "Your answer"),
          h("p", { class: "q-text" }, typedAnswer(field.value)),
        );
        area.replaceChildren(done);
        done.focus({ preventScroll: true });
        return;
      }
      if (before.kind === "sent") mount();
      refresh();
      if (next.kind === "failed") {
        const notice = errorNotice(next.error, { retry: hooks.send, signIn: hooks.signIn });
        lowerHeading(notice);
        notice.tabIndex = -1;
        notice.dataset["key"] = `error:${key}`;
        slot.append(notice);
        notice.focus({ preventScroll: true });
      } else if (
        (next.kind === "open" && before.kind === "sending") ||
        (next.kind === "sending" && before.kind === "failed")
      ) {
        send.focus({ preventScroll: true });
      }
    },
  };
  card.update(item, now);
  refresh();
  return card;
}
