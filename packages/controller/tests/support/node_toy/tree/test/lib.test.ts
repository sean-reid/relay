import { describe, expect, it } from "vitest";
import { shout, total } from "../src/lib.ts";

describe("lib", () => {
  it("adds", () => {
    expect(total([1, 2, 3])).toBe(6);
  });

  it("uppercases", () => {
    expect(shout("hi")).toBe("HI!");
  });
});
