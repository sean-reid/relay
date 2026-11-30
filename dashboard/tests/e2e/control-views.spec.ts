import type { Page } from "@playwright/test";
import { requestApplied, seedControl, urls, type Controlled } from "./backend.ts";
import {
  asOwner,
  control,
  confirmGroup,
  DAMAGED,
  expectNoSideScroll,
  expectOneLine,
  expectTouchable,
  HELD,
  hold,
  live,
  posts,
  state,
  status,
} from "./control-parts.ts";
import {
  advanceUntil,
  bearerOf,
  expect,
  expectAccessible,
  injectApi,
  quiesce,
  shot,
  signIn,
  test,
} from "./helpers.ts";

let ids: Controlled;

test.beforeEach(async () => {
  ids = await seedControl();
});

const pauseAll = (page: Page) => page.getByRole("button", { name: "Pause all", exact: true });
const resumeAll = (page: Page) => page.getByRole("button", { name: "Resume all", exact: true });
const cards = (page: Page) => page.locator(".run-card");

test("Pause all holds the Runs screen behind a banner, and Resume all lifts it", async ({
  page,
}, info) => {
  const sent = posts(page, "/control/pause");
  await signIn(page);
  await expect(cards(page).first()).toBeVisible();
  await expect(pauseAll(page)).toBeVisible();
  await expect(resumeAll(page)).toHaveCount(0);
  await expect(hold(page)).toHaveCount(0);
  const before = await pauseAll(page).boundingBox();
  expect(before?.height ?? 0).toBeGreaterThanOrEqual(44);
  await expectNoSideScroll(page);
  await expect(page.getByRole("heading", { name: "Runs", level: 1 })).toBeVisible();
  await shot(page, info, "control-8-runs");
  await expectAccessible(page);

  await pauseAll(page).click();
  await expect(hold(page).locator("p")).toHaveText(HELD);
  await expect(resumeAll(page)).toBeVisible();
  await expect(resumeAll(page)).toBeFocused();
  await expect(pauseAll(page)).toHaveCount(0);
  await expect(live(page)).toHaveText("Everything is paused.");
  expect(sent).toHaveLength(1);
  expect((await sent[0]?.response())?.status()).toBe(202);
  await expectTouchable(page.locator(".hold-area"));
  await expectOneLine(page.locator(".hold-area"));
  const first = await cards(page).first().boundingBox();
  const height = page.viewportSize()?.height ?? 0;
  expect((first?.y ?? height) + 60).toBeLessThan(height);
  await shot(page, info, "control-9-runs-held");
  await expectAccessible(page);

  await cards(page).first().click();
  await expect(state(page)).toBeVisible();
  await expect(hold(page)).toHaveText(HELD);
  await expect(hold(page).getByRole("button")).toHaveCount(0);

  await page.locator(".back").click();
  await expect(resumeAll(page)).toBeVisible();
  await resumeAll(page).click();
  await expect(pauseAll(page)).toBeVisible();
  await expect(pauseAll(page)).toBeFocused();
  await expect(hold(page)).toHaveCount(0);
  await expect(live(page)).toHaveText("Runs may work again.");

  await cards(page).first().click();
  await expect(state(page)).toBeVisible();
  await expect(hold(page)).toHaveCount(0);
});

test("a run's page shows the banner and drops it on a poll, without a reload", async ({ page }) => {
  await page.clock.install();
  const bearer = bearerOf(page, urls.api);
  await signIn(page, `/runs/${ids.running}`);
  await expect(control(page, "Pause")).toBeVisible();
  await expect(hold(page)).toHaveCount(0);

  expect(await asOwner(page, await bearer, "/control/pause")).toBe(202);
  await advanceUntil(page, async () => (await hold(page).count()) === 1);
  await expect(hold(page)).toHaveText(HELD);
  await expect(live(page)).toHaveText("Everything is paused.");
  await expect(control(page, "Pause")).toBeVisible();

  expect(await asOwner(page, await bearer, "/control/resume")).toBe(202);
  await advanceUntil(page, async () => (await hold(page).count()) === 0);
  await expect(live(page)).toHaveText("Runs may work again.");
});

test("Runs follows another client's pause on its next poll", async ({ page }) => {
  await page.clock.install();
  const bearer = bearerOf(page, urls.api);
  await signIn(page);
  await expect(pauseAll(page)).toBeVisible();
  expect(await asOwner(page, await bearer, "/control/pause")).toBe(202);
  await advanceUntil(page, async () => (await hold(page).count()) === 1);
  await expect(resumeAll(page)).toBeVisible();
  await expect(pauseAll(page)).toHaveCount(0);
});

test("a store switch that cannot be read leaves the list and the run page as they were", async ({
  page,
}) => {
  await injectApi(page, "**/control", 500, {
    error: { code: "store_unavailable", message: "The store did not answer." },
  });
  await signIn(page);
  await expect(cards(page).first()).toBeVisible();
  expect(await cards(page).count()).toBeGreaterThan(3);
  await expect(pauseAll(page)).toHaveCount(0);
  await expect(resumeAll(page)).toHaveCount(0);
  await expect(hold(page)).toHaveCount(0);
  await expect(page.locator(".notice")).toHaveCount(0);
  await expect(page.locator(".banner")).toHaveCount(0);

  await page.goto(`/runs/${ids.running}`);
  await expect(control(page, "Pause")).toBeVisible();
  await expect(hold(page)).toHaveCount(0);
  await expect(page.locator(".notice")).toHaveCount(0);
  await expect(page.locator(".banner")).toHaveCount(0);
});

test("a failed Pause all shows the notice beside the button, which still works", async ({
  page,
}) => {
  let calls = 0;
  await injectApi(
    page,
    "**/control/pause",
    503,
    {
      error: { code: "store_unavailable", message: "The store did not answer in time; try again." },
    },
    { "Retry-After": "7" },
    () => {
      calls += 1;
    },
  );
  await signIn(page);
  await pauseAll(page).click();
  await expect(page.getByRole("heading", { name: "The API had an error" })).toBeVisible();
  await expect(page.locator("[data-key='switch-error']")).toBeFocused();
  await expect(live(page)).toContainText("The request failed.");
  await expect(pauseAll(page)).toBeVisible();
  await expect(pauseAll(page)).not.toHaveAttribute("aria-disabled", "true");
  await expect(cards(page).first()).toBeVisible();
  await expectAccessible(page);

  await pauseAll(page).click();
  await expect.poll(() => calls).toBe(2);
});

test("a double tap on Pause all and a held Enter each send one request", async ({ page }) => {
  const sent = posts(page, "/control/pause");
  await signIn(page);
  await pauseAll(page).dblclick();
  await expect(hold(page)).toBeVisible();
  await quiesce(page);
  expect(sent).toHaveLength(1);

  const resumed = posts(page, "/control/resume");
  await resumeAll(page).focus();
  await page.keyboard.down("Enter");
  for (let repeat = 0; repeat < 5; repeat += 1) await page.keyboard.down("Enter");
  await page.keyboard.up("Enter");
  await expect(pauseAll(page)).toBeVisible();
  await quiesce(page);
  expect(resumed).toHaveLength(1);
});

test("a run whose last request cannot be read says so and offers no buttons", async ({
  page,
}, info) => {
  await signIn(page, `/runs/${ids.damaged}`);
  await expect(state(page)).toContainText(DAMAGED);
  await expect(state(page).getByRole("button")).toHaveCount(0);
  await expectNoSideScroll(page);
  await shot(page, info, "control-7-damaged");
  await expectAccessible(page);
});

test("a publishing run shows Publish on top and the controls apart below it", async ({
  page,
}, info) => {
  await signIn(page, `/runs/${ids.publishing}`);
  const publish = page.getByRole("button", { name: "Publish", exact: true });
  await expect(publish).toBeVisible();
  const above = await publish.boundingBox();
  for (const name of ["Pause", "Cancel run"]) {
    await expect(control(page, name)).toBeVisible();
    const below = await control(page, name).boundingBox();
    expect(below?.y ?? 0).toBeGreaterThanOrEqual((above?.y ?? 0) + (above?.height ?? 0) + 8);
  }
  await expectTouchable(state(page));
  await expectOneLine(state(page));
  await expectNoSideScroll(page);
  await shot(page, info, "control-6-publishing");
  await expectAccessible(page);

  await control(page, "Cancel run").click();
  await expect(confirmGroup(page)).toBeVisible();
  await expect(publish).toBeVisible();
  await expectAccessible(page);
});

test.describe("dark", () => {
  test.use({ colorScheme: "dark" });

  test("every view of a run passes axe in dark", async ({ page }, info) => {
    await page.clock.install();
    await signIn(page, `/runs/${ids.running}`);
    await expect(control(page, "Pause")).toBeVisible();
    await shot(page, info, "control-1-live-dark");
    await expectAccessible(page);

    await control(page, "Cancel run").click();
    await expect(confirmGroup(page)).toBeVisible();
    await shot(page, info, "control-4-confirm-dark");
    await expectAccessible(page);
    await confirmGroup(page).getByRole("button", { name: "Keep running" }).click();

    await control(page, "Pause").click();
    await expect(status(page)).toContainText("Pause requested");
    await shot(page, info, "control-2-pause-requested-dark");
    await expectAccessible(page);

    expect(await requestApplied(ids.running)).toBe("paused");
    await advanceUntil(page, async () => (await status(page).count()) === 0);
    await expect(control(page, "Resume")).toBeVisible();
    await shot(page, info, "control-3-paused-dark");
    await expectAccessible(page);

    await control(page, "Cancel run").click();
    await confirmGroup(page).getByRole("button", { name: "Cancel run" }).click();
    await expect(status(page)).toContainText("Cancel requested");
    await shot(page, info, "control-5-cancel-requested-dark");
    await expectAccessible(page);
  });

  test("Runs, its banner, the damaged line and the publishing run pass axe in dark", async ({
    page,
  }, info) => {
    await signIn(page);
    await expect(pauseAll(page)).toBeVisible();
    await shot(page, info, "control-8-runs-dark");
    await expectAccessible(page);

    await pauseAll(page).click();
    await expect(hold(page)).toBeVisible();
    await shot(page, info, "control-9-runs-held-dark");
    await expectAccessible(page);

    await page.goto(`/runs/${ids.damaged}`);
    await expect(state(page)).toContainText(DAMAGED);
    await shot(page, info, "control-7-damaged-dark");
    await expectAccessible(page);

    await page.goto(`/runs/${ids.publishing}`);
    await expect(control(page, "Pause")).toBeVisible();
    await shot(page, info, "control-6-publishing-dark");
    await expectAccessible(page);
  });
});
