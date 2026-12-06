import { expect, it } from "vitest";
import { parseNumbers } from "../src/lib.ts";

it("parses a list and refuses a fraction", () => {
  expect(parseNumbers("4,5,-6")).toEqual([4, 5, -6]);
  expect(() => parseNumbers("1.5")).toThrow();
});
