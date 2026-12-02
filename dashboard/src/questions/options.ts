import type { Question } from "../api/types.ts";

const LABEL_LIMIT = 80;
const MIN_OPTIONS = 2;
const MAX_OPTIONS = 6;
const ABBREVIATIONS = new Set(["e.g", "i.e", "vs", "etc", "cf"]);
const PAUSES = ",;:(";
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

function sentenceEnd(words: string): number {
  for (const found of words.matchAll(/[.?!](?= |$)/g)) {
    const end = found.index + 1;
    const after = words.slice(end).trimStart();
    const word = words.slice(0, found.index).split(" ").pop() ?? "";
    if (ABBREVIATIONS.has(word.toLowerCase())) continue;
    if (after === "" || /^[\p{Lu}0-9([{]/u.test(after)) return end;
  }
  return words.length;
}

function label(option: string): string {
  const words = option.split(/\s+/).filter(Boolean).join(" ");
  const space = words.indexOf(" ");
  const marker = words.slice(0, space);
  const body = words.slice(space + 1);
  const first = body.slice(0, sentenceEnd(body)).replace(/\.+$/, "");
  if (Array.from(`${marker} ${first}`).length <= LABEL_LIMIT) return `${marker} ${first}`;
  const letters = Array.from(words);
  for (let stop = Math.min(LABEL_LIMIT, letters.length - 1); stop > 0; stop -= 1) {
    const prefix = letters.slice(0, stop).join("").trimEnd();
    if (PAUSES.includes(letters[stop] ?? "") && prefix.split(" ").length > 3) return prefix;
  }
  const room = LABEL_LIMIT - 1;
  let cut = letters.slice(0, room).join("");
  if (letters[room] !== " " && cut.slice(cut.indexOf(" ") + 1).includes(" ")) {
    cut = cut.slice(0, cut.lastIndexOf(" "));
  }
  return `${cut.replace(/[ ,;:]+$/, "")}\u2026`;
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
