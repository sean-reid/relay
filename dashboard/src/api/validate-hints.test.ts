import { describe, expect, it, vi } from "vitest";
import { hint, hintResult, lenientHints } from "./validate-hints.ts";
import { MalformedError } from "./shape.ts";

const good = {
  hint_id: "h-000000000001",
  run_id: "r",
  task_id: "api",
  text: "look in the lexer",
  given_by: { kind: "owner", id: "o" },
  given_at: "2026-11-27T10:00:00Z",
  delivered_to: null,
  delivered_at: null,
  version: 0,
};

describe("hint", () => {
  it("reads a waiting and a delivered hint", () => {
    expect(hint(good).text).toBe("look in the lexer");
    const sent = { ...good, delivered_to: "api-1", delivered_at: "2026-11-27T10:01:00Z" };
    expect(hint(sent).delivered_to).toBe("api-1");
  });
  it("refuses a hint delivered to an attempt with no time, or the reverse", () => {
    expect(() => hint({ ...good, delivered_to: "api-1" })).toThrow(MalformedError);
    expect(() => hint({ ...good, delivered_at: "2026-11-27T10:01:00Z" })).toThrow(MalformedError);
  });
  it("refuses a hint with no text", () => {
    expect(() => hint({ ...good, text: undefined })).toThrow(MalformedError);
  });
  it("reads the hint out of the reply", () => {
    expect(hintResult({ hint: good }).hint_id).toBe(good.hint_id);
    expect(() => hintResult({})).toThrow(MalformedError);
  });
});

describe("lenientHints", () => {
  it("leaves out what it cannot read and keeps the rest", () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    expect(lenientHints([good, { nope: 1 }])).toEqual([good]);
    expect(lenientHints("x")).toEqual([]);
    expect(lenientHints(undefined)).toEqual([]);
    expect(warn).toHaveBeenCalledTimes(2);
    warn.mockRestore();
  });
});
