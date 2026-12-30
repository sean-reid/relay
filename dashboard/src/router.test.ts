import { afterEach, describe, expect, it, vi } from "vitest";
import { here } from "./router.ts";

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("here", () => {
  it("keeps the query and the fragment for the return from sign-in", () => {
    vi.stubGlobal("location", { pathname: "/questions", search: "?a=1", hash: "#question-r-q" });
    expect(here()).toBe("/questions?a=1#question-r-q");
  });
});
