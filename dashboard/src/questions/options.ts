import type { Question } from "../api/types.ts";

// The same rules as relay_domain/options.py; both read fixtures/question-options.json.
const LABEL_LIMIT = 80;
const MIN_OPTIONS = 2;
const MAX_OPTIONS = 6;
const MAX_TEXT = 4000;
const WS = "[ \\t\\r\\n\\f\\v\\u00a0]";
const SPLIT = new RegExp(`${WS}+`);
const TRIM = new RegExp(`^${WS}+|${WS}+$`, "g");
const TRIM_END = new RegExp(`${WS}+$`);
const TRIM_START = new RegExp(`^${WS}+`);
const BLANK = /\n[ \t\r\f\v\u00a0]*\n/;
const SENTENCE_END = new RegExp(`[.?!](?=${WS}|$)`, "g");
const CONTENT = /[^ \t\r\n\f\v\u00a0\p{P}]/u;
const UPPER = /^\p{Lu}/u;
const CODE_MASK = "\u0001";
const LETTERS = "abcdefghijklmnopqrstuvwxyz";
const ABBREVIATIONS = new Set(["e.g", "i.e", "vs", "etc", "cf"]);
const OPENING = "0123456789([{";
const STOPS = ".:?!;";

const position = {
  letter: (found: string): number => LETTERS.indexOf(found),
  number: (found: string): number => Number(found) - 1,
};

function marker(body: string): RegExp {
  return new RegExp(`(?<![^ \\t\\r\\n\\f\\v\\u00a0])${body}(?=${WS})`, "g");
}

const STYLES: readonly (readonly [RegExp, (found: string) => number])[] = [
  [marker("\\(([a-z])\\)"), position.letter],
  [marker("([a-z])\\)"), position.letter],
  [marker("\\(([0-9]{1,3})\\)"), position.number],
  [marker("([0-9]{1,3})\\."), position.number],
  [marker("([0-9]{1,3})\\)"), position.number],
];

export interface Lifted {
  text: string;
  choices: string[];
}

const trim = (text: string): string => text.replace(TRIM, "");
const trimStart = (text: string): string => text.replace(TRIM_START, "");
const trimEnd = (text: string): string => text.replace(TRIM_END, "");
const norm = (text: string): string => text.split(SPLIT).filter(Boolean).join(" ");
const content = (body: string): boolean => CONTENT.test(body);
const length = (text: string): number => Array.from(text).length;
const bodyOf = (line: string): string => line.slice(line.indexOf(" ") + 1);

/** Whether a marker at `start` begins the text, begins a line, or follows a sentence stop. */
function opens(seen: string, start: number): boolean {
  const before = seen.slice(0, start);
  if (trim(before.split("\n").pop() ?? "") === "") return true;
  return STOPS.includes(trimEnd(before).slice(-1));
}

function marks(pattern: RegExp, index: (found: string) => number, seen: string): RegExpExecArray[] {
  const found = [...seen.matchAll(pattern)] as RegExpExecArray[];
  const ordered = found.every((match, at) => index(match[1] ?? "") === at);
  const fits = found.length >= MIN_OPTIONS && found.length <= MAX_OPTIONS;
  const first = found[0];
  return ordered && fits && first !== undefined && opens(seen, first.index) ? found : [];
}

/** Where each sentence of `text` ends, just after its `.`, `?` or `!`. */
function ends(text: string): number[] {
  const found: number[] = [];
  for (const stop of text.matchAll(SENTENCE_END)) {
    const word = (text.slice(0, stop.index).split(SPLIT).pop() ?? "").toLowerCase();
    const after = trimStart(text.slice(stop.index + 1));
    if (
      !ABBREVIATIONS.has(word) &&
      (after === "" || UPPER.test(after) || OPENING.includes(after.charAt(0)))
    ) {
      found.push(stop.index + 1);
    }
  }
  return found;
}

/** The last option and what follows it: text after a blank line, or a final question. */
function closing(option: string): [string, string] {
  const blank = BLANK.exec(option);
  if (blank) {
    return [trim(option.slice(0, blank.index)), trim(option.slice(blank.index + blank[0].length))];
  }
  const gap = SPLIT.exec(option);
  const base = gap ? gap.index + gap[0].length : option.length;
  const stops = ends(option.slice(base)).map((end) => base + end);
  const previous = stops[stops.length - 2];
  if (option.endsWith("?") && previous !== undefined && stops[stops.length - 1] === option.length) {
    return [trim(option.slice(0, previous)), trim(option.slice(previous))];
  }
  return [option, ""];
}

function pause(line: string[], at: number): boolean {
  const char = line[at];
  if (char !== undefined && ",;:".includes(char)) return line[at + 1] === " ";
  return char === "(" && line[at - 1] === " ";
}

/** The choice for an option line: its first sentence, else up to a pause, else a cut. */
function label(line: string): string {
  const mark = line.slice(0, line.indexOf(" "));
  const body = bodyOf(line);
  const stops = ends(body);
  const first = body
    .slice(0, stops[0] ?? body.length)
    .replace(/\.+$/, "")
    .replace(/ +$/, "");
  if (content(first) && length(`${mark} ${first}`) <= LABEL_LIMIT) return `${mark} ${first}`;
  const letters = Array.from(line);
  if (letters.length <= LABEL_LIMIT) return line;
  for (let at = LABEL_LIMIT; at > 0; at -= 1) {
    const prefix = letters.slice(0, at).join("").replace(/ +$/, "");
    if (pause(letters, at) && prefix.split(" ").length > 3) return prefix;
  }
  const room = LABEL_LIMIT - 1;
  let cut = letters.slice(0, room).join("");
  if (letters[room] !== " " && cut.slice(cut.indexOf(" ") + 1).includes(" ")) {
    cut = cut.slice(0, cut.lastIndexOf(" "));
  }
  return `${cut.replace(/[ ,;:]+$/, "")}\u2026`;
}

interface Parsed {
  lead: string;
  lines: string[];
  after: string;
}

function parse(text: string): Parsed | null {
  const seen = text.replace(/(`+)[\s\S]*?\1/g, (code) => CODE_MASK.repeat(code.length));
  const lists = STYLES.map(([pattern, index]) => marks(pattern, index, seen)).filter(
    (found) => found.length > 0,
  );
  const [found] = lists;
  if (lists.length !== 1 || found === undefined) return null;
  const starts = found.map((match) => match.index);
  const raw = starts.map((start, at) => trim(text.slice(start, starts[at + 1] ?? text.length)));
  const [last, after] = closing(raw[raw.length - 1] ?? "");
  const lines = [...raw.slice(0, -1), last].map(norm);
  if (!lines.every((line) => line.includes(" ") && content(bodyOf(line)))) return null;
  return { lead: trimEnd(text.slice(0, starts[0])), lines, after };
}

/** The text with each inline option on its own line and a choice for each, or the text as it was. */
export function liftOptions(text: string): Lifted {
  const parsed = parse(text);
  if (parsed === null) return { text, choices: [] };
  const { lead, lines, after } = parsed;
  const parts = [...(lead === "" ? [] : [lead]), ...lines, ...(after === "" ? [] : ["", after])];
  const lifted = parts.join("\n");
  if (length(lifted) > MAX_TEXT) return { text, choices: [] };
  return { text: lifted, choices: lines.map(label) };
}

export interface Listed {
  lead: string;
  /** Per option, what its line says beyond its choice's label; empty when the label says it all. */
  notes: string[];
  after: string;
}

const ELLIPSIS = "\u2026";

/** The prose around a question's inline options and each option's own words, or null with no options. */
export function listOptions(question: Question): Listed | null {
  const { text } = question;
  const lifted = liftOptions(text);
  const parsed = lifted.choices.length === 0 ? null : parse(text);
  if (parsed === null || lifted.choices.some((choice, at) => question.choices[at] !== choice)) {
    return null;
  }
  const notes = parsed.lines.map((line, at) => {
    const choice = lifted.choices[at] ?? "";
    if (choice.endsWith(ELLIPSIS)) return line;
    return line.slice(choice.length).replace(/^[ .,;:]+/, "");
  });
  return { lead: parsed.lead, notes, after: parsed.after };
}

/** A question as the card shows it: options listed in the text of one with no choices become choices. */
export function withLiftedOptions(question: Question): Question {
  if (question.choices.length > 0) return question;
  const { text, choices } = liftOptions(question.text);
  return choices.length === 0 ? question : { ...question, text, choices };
}
