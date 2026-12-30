import {
  failureOf,
  type AnswerLinkApi,
  type Answerer,
  type LinkFailure,
  type LinkPage,
  type LinkQuestion,
} from "../api/answer-link.ts";
import { h, replace } from "../dom.ts";
import { defaultLine, dropsTask, kindLabel } from "../questions/state.ts";
import { pill } from "./chrome.ts";

interface Words {
  title: string;
  message: string;
  retry: boolean;
}

const WORDS: Record<LinkFailure, Words> = {
  unknown: {
    title: "This link does not open anything",
    message: "It may have been cut short when it was copied. The dashboard shows what is waiting.",
    retry: false,
  },
  expired: {
    title: "This link has expired",
    message: "A link works for 24 hours. Answer from the dashboard instead.",
    retry: false,
  },
  answered: {
    title: "Already answered",
    message: "This question has an answer, so there is nothing more to send.",
    retry: false,
  },
  changed: {
    title: "The question changed",
    message: "It was updated after this link was sent. The dashboard shows the new one.",
    retry: false,
  },
  login: {
    title: "This one needs you signed in",
    message:
      "A link cannot answer a question about money, scope or the plan. Open the dashboard to answer this one.",
    retry: false,
  },
  invalid: {
    title: "That choice is not on the list",
    message: "Reload the page and pick again.",
    retry: true,
  },
  throttled: {
    title: "Too many tries",
    message: "Wait a minute, then try again.",
    retry: true,
  },
  network: {
    title: "Cannot reach relay",
    message: "Check your connection, then try again.",
    retry: true,
  },
  server: {
    title: "The answer was not accepted",
    message:
      "The API refused it for a reason this page does not know. Try again, or answer from the dashboard.",
    retry: true,
  },
};

const DASHBOARD = "/questions";

function card(...children: (HTMLElement | false)[]): HTMLElement {
  return h(
    "main",
    { class: "login", id: "main", tabindex: "-1" },
    h(
      "section",
      { class: "notice login-card wide" },
      h("p", { class: "brand" }, "relay"),
      ...children,
    ),
  );
}

function dashboardLink(primary: boolean): HTMLElement {
  return h(
    "a",
    { class: primary ? "btn primary" : "btn", href: DASHBOARD, "data-key": "dashboard" },
    "Open the dashboard",
  );
}

function failed(failure: LinkFailure, retry: () => void): HTMLElement {
  const words = WORDS[failure];
  return card(
    h("h1", { "data-key": "title" }, words.title),
    h("p", { class: "muted", role: "alert" }, words.message),
    h(
      "div",
      { class: "actions" },
      words.retry &&
        h("button", { class: "btn primary", type: "button", onclick: retry }, "Try again"),
      dashboardLink(!words.retry),
    ),
  );
}

function sent(question: LinkQuestion, answer: string, drops: boolean): HTMLElement {
  return card(
    h("h1", { "data-key": "title" }, "Sent"),
    h("p", { class: "muted", role: "status" }, `Your answer to ${question.task_id}:`),
    h("p", { class: "q-text", "data-key": "given" }, answer),
    drops && h("p", { class: "warning" }, `The task ${question.task_id} will be stopped.`),
    h("div", { class: "actions" }, dashboardLink(false)),
  );
}

const CLOSED: Record<Answerer, { title: string; lead: string; note: string }> = {
  owner: { title: "Already answered", lead: "The answer to", note: "" },
  default: {
    title: "Already answered",
    lead: "The answer to",
    note: "Nobody answered in time, so the default was taken. ",
  },
  relay: { title: "Question closed", lead: "Relay closed the question to", note: "" },
};

function settled(question: LinkQuestion, answer: string, by: Answerer): HTMLElement {
  const words = CLOSED[by];
  return card(
    h("h1", { "data-key": "title" }, words.title),
    h("p", { class: "muted", role: "status" }, `${words.lead} ${question.task_id}:`),
    h("p", { class: "q-text", "data-key": "given" }, answer),
    h("p", { class: "muted", "data-key": "by" }, `${words.note}This link changed nothing.`),
    h("div", { class: "actions" }, dashboardLink(false)),
  );
}

function confirming(
  question: LinkQuestion,
  index: number,
  busy: boolean,
  confirm: () => void,
): HTMLElement {
  const text = question.choices[index] ?? "";
  return card(
    h(
      "div",
      { class: "row" },
      h("h1", { "data-key": "title" }, `Task ${question.task_id}`),
      pill(kindLabel(question.kind), "warn"),
    ),
    h("p", { class: "q-text", "data-key": "text" }, question.text),
    question.default !== undefined &&
      h(
        "p",
        { class: "m", "data-key": "default" },
        defaultLine(question.default.choice, question.default.at, Date.now()),
      ),
    h(
      "div",
      { class: "choices" },
      h(
        "button",
        {
          class: dropsTask({ asked_by: "worker" }, text)
            ? "btn choice danger"
            : "btn choice primary",
          type: "button",
          "data-key": "confirm",
          disabled: busy,
          "aria-busy": busy ? "true" : undefined,
          onclick: confirm,
        },
        busy ? "Sending" : `Send "${text}"`,
      ),
    ),
  );
}

function asking(
  question: LinkQuestion,
  busy: number | null,
  choose: (index: number) => void,
): HTMLElement {
  const buttons = question.choices.map((text, index) =>
    h(
      "button",
      {
        class: dropsTask({ asked_by: "worker" }, text) ? "btn choice danger" : "btn choice",
        type: "button",
        "data-key": `choice:${index}`,
        disabled: busy !== null,
        "aria-busy": busy === index ? "true" : undefined,
        onclick: () => {
          choose(index);
        },
      },
      busy === index ? "Sending" : text,
    ),
  );
  return card(
    h(
      "div",
      { class: "row" },
      h("h1", { "data-key": "title" }, `Task ${question.task_id}`),
      pill(kindLabel(question.kind), "warn"),
    ),
    h("p", { class: "q-text", "data-key": "text" }, question.text),
    question.default !== undefined &&
      h(
        "p",
        { class: "m", "data-key": "default" },
        defaultLine(question.default.choice, question.default.at, Date.now()),
      ),
    h("div", { class: "choices", role: "group", "aria-label": "Choices" }, ...buttons),
  );
}

/** The page a notification's link opens. It holds no sign-in; the link's token is the proof. */
export function mountAnswerLink(root: HTMLElement, api: AnswerLinkApi, token: string): void {
  const show = (page: HTMLElement): void => {
    replace(root, page);
    const heading = page.querySelector("h1");
    document.title = `${heading?.textContent ?? "Answer"} - relay`;
    page.focus({ preventScroll: true });
  };
  const load = (): void => {
    show(
      card(
        h("h1", {}, "One moment"),
        h("p", { class: "muted", role: "status" }, "Opening the question."),
      ),
    );
    api.show(token).then(
      (opened) => {
        start(opened);
      },
      (error: unknown) => {
        show(failed(failureOf(error), load));
      },
    );
  };
  const start = (opened: LinkPage): void => {
    const { question, option } = opened;
    if (question.answered !== undefined) {
      show(settled(question, question.answered.answer, question.answered.by));
    } else {
      open(question, null, option?.index ?? null);
    }
  };
  const open = (question: LinkQuestion, busy: number | null, only: number | null): void => {
    const send = (index: number): void => {
      open(question, index, only);
      api.choose(token, index).then(
        (given) => {
          show(sent(question, given.answer, given.drops));
        },
        (error: unknown) => {
          const failure = failureOf(error);
          if (failure === "answered" && only !== null) {
            load();
            return;
          }
          show(
            failed(failure, () => {
              open(question, null, only);
            }),
          );
        },
      );
    };
    show(
      only === null
        ? asking(question, busy, send)
        : confirming(question, only, busy !== null, () => {
            send(only);
          }),
    );
  };
  load();
}
