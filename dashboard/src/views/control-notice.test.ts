import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../api/client.ts";
import { stubDom } from "../testing/fake-dom.ts";
import { controlNotice } from "./control-notice.ts";
import { errorNotice } from "./states.ts";

beforeEach(stubDom);
afterEach(() => {
  vi.unstubAllGlobals();
});

const refused = new ApiError("conflict", 409, "A stored record is unread.", "damaged_record");
const handlers = { retry: () => {}, signIn: () => {} };

describe("a request refused for a damaged record", () => {
  it("says beside the controls that nothing was recorded", () => {
    const shown = controlNotice(refused, handlers).textContent;
    expect(shown).toContain("Not recorded");
    expect(shown).toContain("a stored record of this run cannot be read");
  });

  it("does not say elsewhere that the run changed", () => {
    const shown = errorNotice(refused, handlers).textContent;
    expect(shown).toContain("A stored record can't be read");
    expect(shown).not.toContain("That run changed");
  });
});
