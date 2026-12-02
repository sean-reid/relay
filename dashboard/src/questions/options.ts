import type { Question } from "../api/types.ts";

const LABEL_LIMIT = 80;
const MIN_OPTIONS = 2;
const MAX_OPTIONS = 6;
const LETTERS = "abcdefghijklmnopqrstuvwxyz";

const position = {
  letter: (found: string): number => LETTERS.indexOf(found),
  number: (found: string): number => Number(found) - 1,
};

const STYLES: readonly (readonly [RegExp, (found: string) => number])[] = [
  [/(?<!\S)\(([a-z])\)(?=\s)/g, position.letter],
  [/(?<!\S)([a-z])\)(?=\s)/g, position.letter],
  [/(?<!\S)\(([0-9]{1,3})\)(?=\s)/g, position.number],
  [/(?<!\S)([0-9]{1,3})\.(?=\s)/g, position.number],
  [/(?<!\S)([0-9]{1,3})\)(?=\s)/g, position.number],
];

export interface Lifted {
  text: string;
  choices: string[];
}

function marks(pattern: RegExp, index: (found: string) => number, seen: string): RegExpExecArray[] {
  const found = [...seen.matchAll(pattern)] as RegExpExecArray[];
  const ordered = found.every((match, at) => index(match[1] ?? "") === at);
  return ordered && found.length >= MIN_OPTIONS && found.length <= MAX_OPTIONS ? found : [];
}

function label(option: string): string {
  const words = option
    .split(/\s+/)
    .filter((word) => word !== "")
    .join(" ");
  const letters = Array.from(words);
  if (letters.length <= LABEL_LIMIT) return words;
  let cut = letters.slice(0, LABEL_LIMIT).join("");
  if (letters[LABEL_LIMIT] !== " ") cut = cut.slice(0, cut.lastIndexOf(" "));
  return cut.includes(" ") ? cut.replace(/[ ,;:]+$/, "") : letters.slice(0, LABEL_LIMIT).join("");
}

/** The text with each inline option on its own line and a choice for each, or the text as it was. */
export function liftOptions(text: string): Lifted {
  const seen = text.replace(/(`+)[\s\S]*?\1/g, (code) => " ".repeat(code.length));
  const lists = STYLES.map(([pattern, index]) => marks(pattern, index, seen)).filter(
    (found) => found.length > 0,
  );
  const [found] = lists;
  if (lists.length !== 1 || found === undefined) return { text, choices: [] };
  const starts = found.map((match) => match.index);
  const ends = [...starts.slice(1), text.length];
  const options = starts.map((start, at) => text.slice(start, ends[at]).trim());
  if (options.some((option) => option.split(/\s+/).length < MIN_OPTIONS)) {
    return { text, choices: [] };
  }
  const lead = text.slice(0, starts[0]).trimEnd();
  return {
    text: [...(lead === "" ? [] : [lead]), ...options].join("\n"),
    choices: options.map(label),
  };
}

/** A question as the card shows it: options listed in the text of one with no choices become choices. */
export function withLiftedOptions(question: Question): Question {
  if (question.choices.length > 0) return question;
  const { text, choices } = liftOptions(question.text);
  return choices.length === 0 ? question : { ...question, text, choices };
}
