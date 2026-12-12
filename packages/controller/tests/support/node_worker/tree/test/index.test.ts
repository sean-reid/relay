import { SELF } from "cloudflare:test";
import { expect, it } from "vitest";

it("greets by name", async () => {
  const response = await SELF.fetch("https://example.com/?name=relay");
  expect(await response.text()).toBe("hello relay");
});
