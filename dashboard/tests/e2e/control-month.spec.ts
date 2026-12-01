import type { Page } from "@playwright/test";
import { holdMonth, seedControl, urls, type Controlled } from "./backend.ts";
import {
  asOwner,
  expectNoSideScroll,
  HELD,
  hold,
  live,
  monthHeld,
  state,
} from "./control-parts.ts";
import {
  advanceUntil,
  bearerOf,
  expect,
  expectAccessible,
  injectApi,
  shot,
  signIn,
  test,
} from "./helpers.ts";

let ids: Controlled;

test.beforeEach(async () => {
  ids = await seedControl();
  await holdMonth();
});

const pauseAll = (page: Page) => page.getByRole("button", { name: "Pause all", exact: true });
const resumeAll = (page: Page) => page.getByRole("button", { name: "Resume all", exact: true });
const cards = (page: Page) => page.locator(".run-card");

async function expectFirstCardOnScreen(page: Page): Promise<void> {
  const first = await cards(page).first().boundingBox();
  const height = page.viewportSize()?.height ?? 0;
  expect((first?.y ?? height) + 60).toBeLessThan(height);
}

test(
  "a month hold says why on Runs and on a run's page, with no way to resume",
  { tag: "@layout" },
  async ({ page }, info) => {
    await signIn(page);
    await expect(cards(page).first()).toBeVisible();
    await expect(hold(page).locator("p")).toHaveText(monthHeld());
    await expect(hold(page).getByRole("button")).toHaveText("Pause all");
    await expect(resumeAll(page)).toHaveCount(0);
    await expect(pauseAll(page)).toBeVisible();
    expect((await pauseAll(page).boundingBox())?.height ?? 0).toBeGreaterThanOrEqual(44);
    await expectNoSideScroll(page);
    await expectFirstCardOnScreen(page);
    await shot(page, info, "control-month-runs");
    await expectAccessible(page);

    await cards(page).first().click();
    await expect(state(page)).toBeVisible();
    await expect(hold(page)).toHaveText(monthHeld());
    await expect(hold(page).getByRole("button")).toHaveCount(0);
    await expect(resumeAll(page)).toHaveCount(0);
    await expectNoSideScroll(page);
    await shot(page, info, "control-month-run");
    await expectAccessible(page);
  },
);

test("Runs follows the hold when the owner has taken it over", async ({ page }) => {
  await page.clock.install();
  const bearer = bearerOf(page, urls.api);
  await signIn(page);
  await expect(hold(page).locator("p")).toHaveText(monthHeld());
  expect(await asOwner(page, await bearer, "/control/resume")).toBe(202);
  expect(await asOwner(page, await bearer, "/control/pause")).toBe(202);
  await advanceUntil(page, async () => HELD.test(await hold(page).locator("p").innerText()));
  await expect(resumeAll(page)).toBeVisible();
  await expect(pauseAll(page)).toHaveCount(0);
  await expect(live(page)).toHaveText("Everything is paused.");
});

test("the owner's pause on top of a month hold becomes the owner's hold", async ({ page }) => {
  await signIn(page);
  await expect(hold(page).locator("p")).toHaveText(monthHeld());
  await pauseAll(page).click();
  await expect(hold(page).locator("p")).toHaveText(HELD);
  await expect(resumeAll(page)).toBeVisible();
  await expect(resumeAll(page)).toBeFocused();
  await expect(pauseAll(page)).toHaveCount(0);
  await expect(live(page)).toHaveText("Everything is paused.");

  await cards(page).first().click();
  await expect(state(page)).toBeVisible();
  await expect(hold(page)).toHaveText(HELD);
});

test("a Pause answered without taking the hold over keeps focus on Pause all", async ({ page }) => {
  await injectApi(page, "**/control/pause", 202, {
    paused: true,
    changed_by: { kind: "controller", id: "month-limit" },
    changed_at: new Date().toISOString(),
    spans: [],
    version: 1,
  });
  await signIn(page);
  await expect(hold(page).locator("p")).toHaveText(monthHeld());
  await pauseAll(page).click();
  await expect(pauseAll(page)).toBeFocused();
  await expect(hold(page).locator("p")).toHaveText(monthHeld());
  await expect(resumeAll(page)).toHaveCount(0);
});

test.describe("dark", () => {
  test.use({ colorScheme: "dark" });

  test("the month banner passes axe in dark on both pages", async ({ page }, info) => {
    await signIn(page);
    await expect(hold(page).locator("p")).toHaveText(monthHeld());
    await shot(page, info, "control-month-runs-dark");
    await expectAccessible(page);

    await page.goto(`/runs/${ids.running}`);
    await expect(hold(page)).toHaveText(monthHeld());
    await shot(page, info, "control-month-run-dark");
    await expectAccessible(page);
  });
});
