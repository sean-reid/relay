import { expect, it } from "vitest";
import { shout, total } from "../../src/lib.ts";

it("total of nothing is zero", () => {
  expect(total([])).toBe(0);
});

it("total counts negatives", () => {
  expect(total([-4, 1])).toBe(-3);
});

it("shout of nothing is a bang", () => {
  expect(shout("")).toBe("!");
});
