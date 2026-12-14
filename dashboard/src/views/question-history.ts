import type { Question } from "../api/types.ts";
import { h } from "../dom.ts";
import { formatClock, relativeTime, shortId } from "../format.ts";
import { defaultLine, kindLabel, questionAnchor } from "../questions/state.ts";

const UUID = /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;

/** Who answered, shortened when the name is a bare identity id. */
export function answeredBy(actor: { kind: string; id: string }): string {
  if (actor.kind === "default") return "the default answer";
  return UUID.test(actor.id) ? `${actor.kind} ${shortId(actor.id)}` : actor.id;
}

function one(question: Question, now: number): HTMLElement {
  const answered = question.answer !== null && question.answered_by !== null;
  return h(
    "li",
    { class: "asked", "data-key": `asked:${question.run_id}/${question.question_id}` },
    h("p", { class: "m" }, `${kindLabel(question.kind)} · ${relativeTime(question.asked_at, now)}`),
    h("p", { class: "q-text" }, question.text),
    answered && question.answered_by !== null && question.answered_at !== null
      ? h(
          "div",
          { class: "given" },
          h(
            "p",
            { class: "m" },
            `Answered by ${answeredBy(question.answered_by)} · ${formatClock(question.answered_at, now)}`,
          ),
          h("p", { class: "q-text" }, question.answer),
        )
      : h(
          "p",
          { class: "m" },
          question.default_choice !== undefined && question.default_at !== undefined
            ? `${defaultLine(question.default_choice, question.default_at, now)} `
            : "",
          "Waiting for your answer. ",
          h(
            "a",
            {
              href: `/questions#${questionAnchor(question)}`,
              "data-link": true,
              "data-key": `answer-link:${question.run_id}/${question.question_id}`,
            },
            "Answer it on the Questions tab",
          ),
        ),
  );
}

/** The questions one task asked, with their answers. Null when it asked none. */
export function taskQuestions(questions: readonly Question[], now: number): HTMLElement | null {
  if (questions.length === 0) return null;
  return h(
    "ul",
    { class: "asks", "aria-label": "Questions" },
    ...questions.map((q) => one(q, now)),
  );
}
