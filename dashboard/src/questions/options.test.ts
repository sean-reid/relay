import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import type { Question } from "../api/types.ts";
import { liftOptions, withLiftedOptions } from "./options.ts";

interface Case {
  name: string;
  text: string;
  lifted: string;
  choices: string[];
}

const SHARED = join(import.meta.dirname, "..", "..", "..", "fixtures", "question-options.json");
const { cases } = JSON.parse(readFileSync(SHARED, "utf8")) as { cases: Case[] };

function asked(text: string, choices: string[] = []): Question {
  return { text, choices } as Question;
}

describe("liftOptions", () => {
  it.each(cases.map((item) => [item.name, item] as const))("%s", (_name, item) => {
    expect(liftOptions(item.text)).toEqual({ text: item.lifted, choices: item.choices });
  });

  it.each(cases.map((item) => [item.name, item] as const))("%s, lifted twice", (_name, item) => {
    const once = liftOptions(item.text);
    expect(liftOptions(once.text)).toEqual(once);
  });

  it("keeps every word and fits every choice in 80 characters", () => {
    for (const item of cases) {
      const { text, choices } = liftOptions(item.text);
      expect(text.split(/\s+/).filter(Boolean)).toEqual(item.text.split(/\s+/).filter(Boolean));
      expect(choices.length).toBeLessThanOrEqual(6);
      for (const choice of choices) expect(Array.from(choice).length).toBeLessThanOrEqual(80);
    }
  });
});

describe("withLiftedOptions", () => {
  it("gives an older question with options in its text its choices", () => {
    const first = cases[0];
    expect(first).toBeDefined();
    const shown = withLiftedOptions(asked(first?.text ?? ""));
    expect(shown.text).toBe(first?.lifted);
    expect(shown.choices).toEqual(first?.choices);
  });

  it("leaves a question that has choices alone", () => {
    const question = asked("Pick: (a) Keep it (b) Drop it", ["Keep", "Drop"]);
    expect(withLiftedOptions(question)).toBe(question);
  });

  it("leaves a question without a list alone", () => {
    const question = asked("The check wants A and the brief wants B.");
    expect(withLiftedOptions(question)).toBe(question);
  });
});
