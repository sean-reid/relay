import { describe, expect, it } from "vitest";
import { answeredBy } from "./question-history.ts";

describe("answeredBy", () => {
  it("shortens an identity id and keeps a name", () => {
    expect(answeredBy({ kind: "owner", id: "0194f5a0-0000-7000-8000-000000000001" })).toBe(
      "owner 0194f5a0",
    );
    expect(answeredBy({ kind: "owner", id: "seanreid" })).toBe("seanreid");
  });

  it("says the default answered, not a person", () => {
    expect(answeredBy({ kind: "default", id: "default" })).toBe("the default answer");
  });
});
