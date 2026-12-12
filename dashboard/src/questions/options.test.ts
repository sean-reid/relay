import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import type { Question } from "../api/types.ts";
import { liftOptions, listOptions, withLiftedOptions } from "./options.ts";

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
      for (const choice of choices) {
        expect(Array.from(choice).length).toBeLessThanOrEqual(80);
        expect(choice).toBe(choice.trim());
      }
      expect(Array.from(text).length).toBeLessThanOrEqual(4000);
    }
  });

  it("starts each option line with its label and collapses whitespace inside it", () => {
    for (const item of cases) {
      const { text, choices } = liftOptions(item.text);
      const lines = text.split("\n");
      for (const choice of choices) {
        const stem = choice.replace(/\u2026$/, "");
        const [line, ...more] = lines.filter((candidate) => candidate.startsWith(stem));
        expect(more).toEqual([]);
        expect(line).not.toMatch(/ {2}|\t/);
      }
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

describe("listOptions", () => {
  it("splits the text around the options, with what each says beyond its label", () => {
    const text =
      "Which way? (a) Keep it. It is the safe one. (b) Drop it (c) Wait, and ask again later. Which one?";
    const listed = listOptions(withLiftedOptions(asked(text)));
    expect(listed).toEqual({
      lead: "Which way?",
      notes: ["It is the safe one.", "", ""],
      after: "Which one?",
    });
  });

  it("gives a cut label the whole line", () => {
    const long = "w".repeat(60);
    const text = `Pick: (a) ${long} ${long} then more (b) Drop it`;
    const listed = listOptions(withLiftedOptions(asked(text)));
    expect(listed?.notes[0]).toBe(`(a) ${long} ${long} then more`);
    expect(listed?.notes[1]).toBe("");
  });

  it("gives a label cut at a comma the rest of the line", () => {
    const first = "Keep the existing behaviour and report the failing case to the owner, then wait";
    const listed = listOptions(
      withLiftedOptions(asked(`Pick: (a) ${first} for a reply (b) Drop it`)),
    );
    expect(listed?.notes[0]).toBe("then wait for a reply");
  });

  it("keeps a trailing question mark or exclamation mark in the label", () => {
    const text = "Pick: (a) Keep it? Yes, the tests pass. (b) Drop it! It is unused. (c) Wait";
    const choices = withLiftedOptions(asked(text)).choices;
    expect(choices).toEqual(["(a) Keep it?", "(b) Drop it!", "(c) Wait"]);
    expect(listOptions(withLiftedOptions(asked(text)))?.notes).toEqual([
      "Yes, the tests pass.",
      "It is unused.",
      "",
    ]);
  });

  it("has an empty lead when the text starts with the options", () => {
    const listed = listOptions(withLiftedOptions(asked("(a) Keep it. Safe. (b) Drop it. Risky.")));
    expect(listed).toEqual({ lead: "", notes: ["Safe.", "Risky."], after: "" });
  });

  it("keeps every word of every fixture across the label and its note", () => {
    for (const item of cases.filter((found) => found.choices.length > 0)) {
      const listed = listOptions(withLiftedOptions(asked(item.text)));
      expect(listed).not.toBeNull();
      const lines = liftOptions(item.text)
        .text.split("\n")
        .filter((line) =>
          item.choices.some((choice) => line.startsWith(choice.replace(/\u2026$/, ""))),
        );
      expect(listed?.notes).toHaveLength(item.choices.length);
      for (const [at, choice] of item.choices.entries()) {
        const note = listed?.notes[at] ?? "";
        const words = (choice.endsWith("\u2026") ? note : `${choice} ${note}`).replace(
          /[.,;:]/g,
          "",
        );
        expect(words.split(/\s+/).filter(Boolean)).toEqual(
          (lines[at] ?? "")
            .replace(/[.,;:]/g, "")
            .split(/\s+/)
            .filter(Boolean),
        );
      }
    }
  });

  it("is null for a question with no options or with choices of its own", () => {
    expect(listOptions(asked("The check wants A and the brief wants B."))).toBeNull();
    expect(listOptions(asked("Pick: (a) Keep it (b) Drop it", ["Keep", "Drop"]))).toBeNull();
  });
});
