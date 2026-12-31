import type { Locator, Page } from "@playwright/test";
import { seedCarrying, type Carrying, type Seeded } from "./backend.ts";
import { expect, expectAccessible, openDetails, shot, signIn, test } from "./helpers.ts";

let ids: Seeded & Carrying;

test.beforeEach(async () => {
  ids = await seedCarrying();
});

function task(page: Page, name: string): Locator {
  return page
    .locator("article")
    .filter({ has: page.getByRole("heading", { name, exact: true, level: 3 }) })
    .last();
}

async function expectNoSidewaysScroll(page: Page): Promise<void> {
  const wide = await page.evaluate(
    () => document.documentElement.scrollWidth > document.documentElement.clientWidth,
  );
  expect(wide).toBe(false);
}

async function expectTouchTargets(target: Locator): Promise<void> {
  for (const link of await target.getByRole("link").all()) {
    const box = await link.boundingBox();
    expect(box?.height ?? 0).toBeGreaterThanOrEqual(44);
  }
}

test("a task carried from an earlier run says so, links to it and shows the old spend @layout", async ({
  page,
}, info) => {
  await signIn(page, `/runs/${ids.carrying}`);
  const api = task(page, "api");
  await expect(api).toContainText("Reused from an earlier run.");
  await expect(api).toContainText("accepted");
  await openDetails(page, "api");
  const origin = api.locator('[data-key="carried:api"]');
  await expect(origin).toContainText("Reused from run");
  await expect(origin).toContainText("attempt api-1");
  await expect(api).toContainText("$0.01 was spent there, not counted here.");
  await expect(api).not.toContainText("No attempt has started");
  await expectTouchTargets(api);
  await expect(task(page, "cli")).toContainText("reused");

  const guide = task(page, "guide");
  await expect(guide).not.toContainText(/reused/i);
  await expect(guide).toContainText("Attempt 1");
  await expect(page.locator('[data-key="untried"]')).toHaveCount(0);
  await expectNoSidewaysScroll(page);
  await shot(page, info, "carry-run", true);
  await expectAccessible(page);

  await page.emulateMedia({ colorScheme: "dark" });
  await expect(api).toContainText("reused");
  await shot(page, info, "carry-run-dark", true);
  await expectAccessible(page);
  await page.emulateMedia({ colorScheme: "light" });

  await origin.getByRole("link").click();
  await expect(page).toHaveURL(/\/runs\/[0-9a-f-]+$/);
  await expect(page.getByRole("heading", { name: "carry-source", level: 1 })).toBeVisible();
});

test("a task the carry record reopened gives its reason, and an untried carry says so @layout", async ({
  page,
}, info) => {
  await signIn(page, `/runs/${ids.reopening}`);
  await openDetails(page, "run");
  await expect(page.locator('[data-key="untried"]')).toContainText(
    "It is tried when the run starts",
  );
  const api = task(page, "api");
  await expect(api).toContainText("run again");
  await expect(api).toContainText("Run again: check api-has-reach changed");
  await expect(api).not.toContainText("reused");
  const guide = task(page, "guide");
  await expect(guide).toContainText("Run again: its dependency api runs again");
  await expect(task(page, "cli")).toContainText("reused");
  await expect(task(page, "cli")).not.toContainText("run again");
  await expectNoSidewaysScroll(page);
  await shot(page, info, "carry-reopened", true);
  await expectAccessible(page);

  await page.emulateMedia({ colorScheme: "dark" });
  await expect(api).toContainText("Run again");
  await shot(page, info, "carry-reopened-dark", true);
  await page.emulateMedia({ colorScheme: "light" });
});

test("a task reopened when the run started gives its reason, and a failed attempt copies its open command @layout", async ({
  page,
  context,
}, info) => {
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  await signIn(page, `/runs/${ids.started}`);
  const why = "dependencies changed in environment shell@project";
  const api = task(page, "api");
  await expect(api).toContainText(`Run again: ${why}`);
  await expect(task(page, "cli")).toContainText(`Run again: ${why}`);
  await expect(task(page, "guide")).toContainText("Run again: its dependency api stays open");
  await expect(api).not.toContainText("Reused from run");

  const copy = api.getByRole("button", { name: "Copy the command that opens attempt 1 of api" });
  await expect(copy).toHaveText("Copy command");
  const output = api.getByRole("button", {
    name: "Show output of api-has-reach, attempt 1 of api",
  });
  await expect(output).toHaveText("Show output");
  await expect(api.getByRole("button")).toHaveText(["Show output", "Copy command"]);
  await expect(task(page, "cli").getByRole("button")).toHaveCount(0);
  const box = await copy.boundingBox();
  expect(box?.height ?? 0).toBeGreaterThanOrEqual(44);
  expect(box?.width ?? 0).toBeGreaterThanOrEqual(44);
  await expectNoSidewaysScroll(page);

  await copy.focus();
  await page.keyboard.press("Enter");
  await expect(copy).toHaveText("Copied");
  const copied = await page.evaluate(() => navigator.clipboard.readText());
  expect(copied).toBe(`relay attempt open ${ids.started} api 1`);
  await shot(page, info, "reopened-at-start", true);
  await expectAccessible(page);

  await page.emulateMedia({ colorScheme: "dark" });
  await expect(copy).toBeVisible();
  await shot(page, info, "reopened-at-start-dark", true);
  await expectAccessible(page);
  await page.emulateMedia({ colorScheme: "light" });
  await expect(copy).toHaveText("Copy command");
});

test("a run whose carry record cannot be read says so and still shows its tasks @layout", async ({
  page,
}, info) => {
  await signIn(page, `/runs/${ids.damaged}`);
  await expect(page.locator('[data-key="carry-damaged"]')).toContainText(
    "reused from an earlier run could not be read",
  );
  await expect(task(page, "api")).toBeVisible();
  await expect(task(page, "api")).toContainText("Reused from run");
  await expect(task(page, "api")).not.toContainText("was spent there");
  await expectNoSidewaysScroll(page);
  await shot(page, info, "carry-damaged", true);
  await expectAccessible(page);

  await page.emulateMedia({ colorScheme: "dark" });
  await expect(page.locator('[data-key="carry-damaged"]')).toBeVisible();
  await shot(page, info, "carry-damaged-dark", true);
  await expectAccessible(page);
  await page.emulateMedia({ colorScheme: "light" });
});

test("a task that split shows its plan with the sub-tasks nested and the join marked @layout", async ({
  page,
}, info) => {
  await signIn(page, `/runs/${ids.split}`);
  const api = task(page, "api");
  await expect(api).toContainText(
    "Split into 3 tasks: reach and the state names are separate files, joined at the end",
  );
  await openDetails(page, "api");
  await expect(api.getByText("Joined by api-join.")).toBeVisible();
  const nested = api.locator(".subs > article");
  await expect(nested.getByRole("heading", { level: 3 })).toHaveText([
    "api-reach",
    "api-state",
    "api-join",
  ]);
  await expect(nested.nth(2)).toContainText("joined");
  await expect(nested.nth(2)).toContainText("Its commit is what api was accepted with.");
  await expect(nested.nth(0)).not.toContainText("joined");
  await expect(nested.nth(0)).toContainText("Attempt 1");
  await expect(nested.nth(0)).toContainText("$0.01");
  await expect(page.locator("article > .row h3", { hasText: /^api-reach$/ })).toHaveCount(1);
  await expectNoSidewaysScroll(page);
  await shot(page, info, "split-joined", true);
  await expectAccessible(page);

  await page.emulateMedia({ colorScheme: "dark" });
  await expect(nested.nth(2)).toContainText("joined");
  await shot(page, info, "split-joined-dark", true);
  await expectAccessible(page);
  await page.emulateMedia({ colorScheme: "light" });
});

test("a task still splitting reads splitting and has no join yet @layout", async ({
  page,
}, info) => {
  await signIn(page, `/runs/${ids.splitting}`);
  const api = task(page, "api");
  await expect(api.locator(".row").first()).toContainText("splitting");
  await expect(api).toContainText("Split into 3 tasks");
  await expect(api).not.toContainText("Joined by");
  const nested = api.locator(".subs > article");
  await expect(nested.nth(0)).toContainText("accepted");
  await expect(nested.nth(2)).toContainText("waiting");
  await expect(nested.nth(2)).not.toContainText("joined");
  await expectNoSidewaysScroll(page);
  await shot(page, info, "split-midway", true);
  await expectAccessible(page);
});
