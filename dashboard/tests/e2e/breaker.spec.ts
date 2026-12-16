import type { Locator, Page } from "@playwright/test";
import { seedBreaker, type Breaking, type Seeded } from "./backend.ts";
import { expect, expectAccessible, shot, signIn, test } from "./helpers.ts";

let ids: Seeded & Breaking;

test.beforeEach(async () => {
  ids = await seedBreaker();
});

const heading = (page: Page): Locator => page.getByRole("heading", { name: "Breaker", level: 2 });
const probes = (page: Page): Locator => page.locator('[data-key^="breaker-probe:"]');

async function expectNoSidewaysScroll(page: Page): Promise<void> {
  const wide = await page.evaluate(
    () => document.documentElement.scrollWidth > document.documentElement.clientWidth,
  );
  expect(wide).toBe(false);
}

test("a run carried to a candidate shows the controller's record between the candidate and the history @layout", async ({
  page,
}, info) => {
  await signIn(page, `/runs/${ids.carried}`);
  await expect(heading(page)).toBeVisible();
  const headings = await page.getByRole("heading", { level: 2 }).allTextContents();
  const names = headings.map((name) => name.trim().toLowerCase());
  expect(names.indexOf("candidate")).toBeGreaterThan(-1);
  expect(names.indexOf("breaker")).toBe(names.indexOf("candidate") + 1);
  expect(names.indexOf("history")).toBe(names.indexOf("breaker") + 1);
  await expect(page.locator('[data-key="breaker"]')).toContainText("with 2 probes. It finished.");
  await expect(probes(page)).toHaveCount(1);
  await expect(probes(page).first()).toContainText("claimed, not confirmed");
  await expect(page.locator('[data-key="breaker-nothing"]')).toHaveText("1 probe found nothing.");
  await expectNoSidewaysScroll(page);
  await shot(page, info, "breaker-carried", true);
});

test("a run the breaker tried shows confirmed breaks first, then the claims, and counts what found nothing @layout", async ({
  page,
}, info) => {
  await signIn(page, `/runs/${ids.found}`);
  await expect(heading(page)).toBeVisible();
  const opening = page.locator('[data-key="breaker"]');
  await expect(opening).toContainText("A model tried to break the combined result with 7 probes.");
  await expect(opening).toContainText("It finished. It cost up to $0.4125.");
  await expect(opening).toContainText("never block a publish");

  await expect(probes(page)).toHaveCount(5);
  await expect(probes(page).nth(0)).toContainText("Breaks the result");
  await expect(probes(page).nth(0)).toContainText("confirmed");
  await expect(probes(page).nth(0)).not.toContainText("claimed");
  await expect(probes(page).nth(0)).toContainText("Exit status 1");
  await expect(probes(page).nth(1)).toContainText("claimed, not confirmed");
  await expect(probes(page).nth(1)).toContainText("Special-cased to the checks");
  await expect(probes(page).nth(1)).not.toContainText("special_cased");
  await expect(probes(page).nth(2)).toContainText("claimed, not confirmed");
  await expect(probes(page).nth(2)).toContainText("It did not fail when run a second time.");
  await expect(page.locator('[data-key="breaker-nothing"]')).toHaveText("2 probes found nothing.");
  await expect(page.getByText("make lint")).toHaveCount(0);

  const held = probes(page).filter({ hasText: "Weakened assertion" });
  await expect(held).toContainText("Explanation not shown.");
  await expect(held).not.toContainText("Generated with");
  await expect(probes(page).filter({ hasText: "A stub passes a check" })).toContainText(
    "Command not shown.",
  );

  await expect(page.locator('[data-key="breaker"] a, [data-key^="breaker-probe"] a')).toHaveCount(
    0,
  );
  for (const code of await probes(page).locator("pre").all()) {
    const box = await code.boundingBox();
    const card = await code.locator("xpath=..").boundingBox();
    expect((box?.x ?? 0) + (box?.width ?? 0)).toBeLessThanOrEqual(
      (card?.x ?? 0) + (card?.width ?? 0) + 1,
    );
  }
  await expectNoSidewaysScroll(page);
  await shot(page, info, "breaker-found", true);
  await expectAccessible(page);

  await page.emulateMedia({ colorScheme: "dark" });
  await expect(probes(page).nth(0)).toBeVisible();
  await shot(page, info, "breaker-found-dark", true);
  await expectAccessible(page);
  await page.emulateMedia({ colorScheme: "light" });
});

test("a breaker that ran out of budget or did not finish says so @layout", async ({
  page,
}, info) => {
  await signIn(page, `/runs/${ids.capped}`);
  await expect(page.locator('[data-key="breaker"]')).toContainText(
    "reported no probes. Its budget ran out before it finished. It cost $1.20.",
  );
  await expect(probes(page)).toHaveCount(0);
  await expect(page.locator('[data-key="breaker-nothing"]')).toHaveCount(0);
  await expectNoSidewaysScroll(page);
  await shot(page, info, "breaker-capped", true);

  await page.goto(`/runs/${ids.unfinished}`);
  await expect(page.locator('[data-key="breaker"]')).toContainText(
    "with 1 probe. It did not finish.",
  );
  await expect(probes(page)).toHaveCount(1);
  await expect(probes(page).first()).toContainText("claimed, not confirmed");
  await expectAccessible(page);
});

test("a run with no record has no section, and a damaged record gives one line @layout", async ({
  page,
}, info) => {
  await signIn(page, `/runs/${ids.waiting}`);
  await expect(page.getByRole("heading", { name: "History", level: 2 })).toBeVisible();
  await expect(heading(page)).toHaveCount(0);

  await page.goto(`/runs/${ids.damaged}`);
  await expect(heading(page)).toBeVisible();
  await expect(page.locator('[data-key="breaker-damaged"]')).toContainText(
    "breaker findings could not be read",
  );
  await expect(probes(page)).toHaveCount(0);
  await expectNoSidewaysScroll(page);
  await shot(page, info, "breaker-damaged", true);
  await expectAccessible(page);
});
