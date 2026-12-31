import type { Page } from "@playwright/test";
import { seedAdvice, type Advised, type Seeded } from "./backend.ts";
import { expect, expectAccessible, openDetails, shot, signIn, test } from "./helpers.ts";

let ids: Seeded & Advised;

test.beforeEach(async () => {
  ids = await seedAdvice();
});

function task(page: Page, name: string) {
  return page.locator("article", { has: page.getByRole("heading", { name }) });
}

async function expectNoSidewaysScroll(page: Page): Promise<void> {
  const wide = await page.evaluate(
    () => document.documentElement.scrollWidth > document.documentElement.clientWidth,
  );
  expect(wide).toBe(false);
}

test("a run submitted with an estimate shows each task's chance of passing and cost range @layout", async ({
  page,
}, info) => {
  await signIn(page, `/runs/${ids.advised}`);
  for (const fold of ["run", "api", "cli", "guide"]) await openDetails(page, fold);
  await expect(page.locator('[data-key="estimate-source"]')).toHaveText(
    /^Chances of passing are estimates from jev-1\.14\.0, asked \d{4}-\d{2}-\d{2}\. They are not measured\.$/,
  );
  await expect(task(page, "api").locator('[data-key="estimate:api"]')).toHaveText(
    "82% chance of passing · likely $0.18 to $0.31 of $1.00 budget",
  );
  await expect(task(page, "cli").locator('[data-key="estimate:cli"]')).toHaveText(
    "47% chance of passing · likely $0.18 to $0.31 of $1.00 budget",
  );
  await expect(task(page, "guide").locator('[data-key="estimate:guide"]')).toHaveText(
    "no cost history (0 of 5 past tasks)",
  );
  await expectNoSidewaysScroll(page);
  await shot(page, info, "advice-run", true);
  await expectAccessible(page);

  await page.emulateMedia({ colorScheme: "dark" });
  await expect(task(page, "api")).toContainText("82% chance of passing");
  await shot(page, info, "advice-run-dark");
  await expectAccessible(page);
  await page.emulateMedia({ colorScheme: "light" });
});

test("a run whose routing service said nothing shows why and no chance @layout", async ({
  page,
}, info) => {
  await signIn(page, `/runs/${ids.unadvised}`);
  for (const fold of ["run", "api"]) await openDetails(page, fold);
  await expect(page.locator('[data-key="estimate-source"]')).toHaveText(
    "No chance of passing: not asked: the repository is not on the list.",
  );
  await expect(task(page, "api")).not.toContainText("chance of passing");
  await expect(task(page, "api").locator('[data-key="estimate:api"]')).toHaveText(
    "likely $0.18 to $0.31 of $1.00 budget",
  );
  await expectNoSidewaysScroll(page);
  await shot(page, info, "advice-run-quiet");
  await expectAccessible(page);
});

test("a run with no estimate shows none", async ({ page }) => {
  await signIn(page, `/runs/${ids.failed}`);
  await expect(page.getByRole("heading", { name: "Tasks" })).toBeVisible();
  await expect(page.locator('[data-key="estimate-source"]')).toHaveCount(0);
  await expect(page.locator('[data-key^="estimate:"]')).toHaveCount(0);
});
