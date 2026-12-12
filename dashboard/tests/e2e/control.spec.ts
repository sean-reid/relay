import type { Page } from "@playwright/test";
import {
  requestApplied,
  runMoved,
  seedControl,
  startApi,
  stopApi,
  urls,
  type Controlled,
} from "./backend.ts";
import {
  asOwner,
  confirmGroup,
  control,
  expectNoSideScroll,
  expectOneLine,
  expectTouchable,
  live,
  posts,
  state,
  status,
  tabTo,
} from "./control-parts.ts";
import {
  advanceUntil,
  bearerOf,
  expect,
  expectAccessible,
  injectApi,
  pollRun,
  quiesce,
  shot,
  signIn,
  test,
} from "./helpers.ts";

let ids: Controlled;

test.beforeEach(async () => {
  ids = await seedControl();
});

const open = (page: Page, id: string) => signIn(page, `/runs/${id}`);

test("pauses a running run: the request shows at once and the page follows the controller @layout", async ({
  page,
}, info) => {
  await page.clock.install();
  const sent = posts(page, "/pause");
  await open(page, ids.running);
  await expect(control(page, "Pause")).toBeVisible();
  await expect(control(page, "Cancel run")).toBeVisible();
  await expect(control(page, "Resume")).toHaveCount(0);
  await expectTouchable(state(page));
  await expectOneLine(state(page));
  await shot(page, info, "control-1-live");
  await expectAccessible(page);

  await control(page, "Pause").click();
  await expect(status(page)).toHaveText(/^Pause requested (just now|\d+ s ago)\.$/);
  await expect(state(page)).toContainText("The attempt in progress finishes first.");
  await expect(control(page, "Resume")).toBeVisible();
  await expect(control(page, "Cancel run")).toBeVisible();
  await expect(control(page, "Pause")).toHaveCount(0);
  await expect(live(page)).toHaveText("Pause requested.");
  await expect(status(page)).toBeFocused();
  expect(sent).toHaveLength(1);
  expect((await sent[0]?.response())?.status()).toBe(202);
  expect(sent[0]?.postData()).toBeNull();
  await expectTouchable(state(page));
  await expectOneLine(state(page));
  await shot(page, info, "control-2-pause-requested");
  await expectAccessible(page);

  await page.reload();
  await expect(status(page)).toContainText("Pause requested");

  expect(await requestApplied(ids.running)).toBe("paused");
  await advanceUntil(page, async () => (await status(page).count()) === 0);
  await expect(state(page)).toContainText("paused");
  await expect(control(page, "Resume")).toBeVisible();
  await expect(control(page, "Resume")).toHaveClass(/primary/);
  await expect(state(page)).not.toContainText("Pause requested");
  await expect(live(page)).toHaveText("The run is paused.");
  await expectTouchable(state(page));
  await shot(page, info, "control-3-paused");
  await expectAccessible(page);
});

test("resumes a paused run, and the page follows the controller back to the queue", async ({
  page,
}) => {
  await page.clock.install();
  await open(page, ids.paused);
  await expect(state(page)).toContainText("paused");
  await expect(control(page, "Pause")).toHaveCount(0);
  await control(page, "Resume").click();

  await expect(status(page)).toHaveText(/^Resume requested (just now|\d+ s ago)\.$/);
  await expect(control(page, "Pause")).toBeVisible();
  await expect(control(page, "Cancel run")).toBeVisible();
  await expect(control(page, "Resume")).toHaveCount(0);
  await expect(live(page)).toHaveText("Resume requested.");

  expect(await requestApplied(ids.paused)).toBe("queued");
  await advanceUntil(page, async () => (await status(page).count()) === 0);
  await expect(state(page)).toContainText("queued");
  await expect(control(page, "Pause")).toBeVisible();
  await expect(live(page)).toHaveText("The run resumed.");
});

test("resumes a run whose pause has not been applied yet", async ({ page }) => {
  const sent = posts(page, "/resume");
  await open(page, ids.running);
  await control(page, "Pause").click();
  await expect(status(page)).toContainText("Pause requested");

  await control(page, "Resume").click();
  await expect(status(page)).toHaveCount(0);
  await expect(control(page, "Pause")).toBeVisible();
  await expect(control(page, "Cancel run")).toBeVisible();
  await expect(control(page, "Resume")).toHaveCount(0);
  await expect(live(page)).toHaveText("Resume requested.");
  expect(sent).toHaveLength(1);
  expect((await sent[0]?.response())?.status()).toBe(202);
});

test("cancelling asks in place, Keep running closes it, and Cancel run records the request @layout", async ({
  page,
}, info) => {
  await page.clock.install();
  const sent = posts(page, "/cancel");
  await open(page, ids.running);
  await control(page, "Cancel run").click();

  const group = confirmGroup(page);
  await expect(group).toBeVisible();
  await expect(group).toContainText(
    "Cancel this run? Accepted work stays on its branch. No pull request is opened.",
  );
  await expect(page.locator("[data-key='cancel-text']")).toBeFocused();
  await expect(control(page, "Pause")).toHaveCount(0);
  await expectTouchable(group);
  await expectOneLine(group);
  await expectNoSideScroll(page);
  await shot(page, info, "control-4-confirm");
  await expectAccessible(page);

  await group.getByRole("button", { name: "Keep running" }).click();
  await expect(group).toHaveCount(0);
  await expect(control(page, "Cancel run")).toBeFocused();
  await expect(control(page, "Pause")).toBeVisible();
  expect(sent).toHaveLength(0);

  await control(page, "Cancel run").click();
  await group.getByRole("button", { name: "Cancel run" }).click();
  await expect(status(page)).toHaveText(
    /^Cancel requested (just now|\d+ s ago)\. Accepted work stays on its branch\.$/,
  );
  await expect(state(page).getByRole("button")).toHaveCount(0);
  await expect(live(page)).toHaveText("Cancel requested.");
  await expect(status(page)).toBeFocused();
  expect(sent).toHaveLength(1);
  await shot(page, info, "control-5-cancel-requested");
  await expectAccessible(page);

  expect(await requestApplied(ids.running)).toBe("cancelled");
  await advanceUntil(page, async () => (await status(page).count()) === 0);
  await expect(state(page)).toContainText("cancelled");
  await expect(state(page).getByRole("button")).toHaveCount(0);
  await expect(live(page)).toHaveText("The run is cancelled.");
  await expect(page.locator(".timeline li").first()).toContainText("cancelled");
});

test("a run that ended in another tab reloads quietly, with no error", async ({ page }) => {
  await open(page, ids.running);
  await expect(control(page, "Pause")).toBeVisible();
  await runMoved(ids.running, "failed");

  const answers: number[] = [];
  page.on("response", (response) => {
    if (response.request().method() === "POST") answers.push(response.status());
  });
  await control(page, "Pause").click();
  await expect.poll(() => answers).toEqual([409]);
  await expect(state(page)).toContainText("failed");
  await expect(state(page).getByRole("button")).toHaveCount(0);
  await expect(page.locator(".banner")).toHaveCount(0);
  await expect(page.locator(".notice")).toHaveCount(0);
  await expect(page.locator("[role='alert']")).toHaveCount(0);
  await expect(page.locator("[data-key='state']")).toBeFocused();
});

test("a cancel asked elsewhere shows as asked, not as an error", async ({ page }) => {
  const bearer = bearerOf(page, urls.api);
  await open(page, ids.running);
  await expect(control(page, "Pause")).toBeVisible();
  expect(await asOwner(page, await bearer, `/runs/${ids.running}/cancel`)).toBe(202);

  await control(page, "Pause").click();
  await expect(status(page)).toContainText("Cancel requested");
  await expect(state(page).getByRole("button")).toHaveCount(0);
  await expect(page.locator(".notice")).toHaveCount(0);
  await expect(page.locator(".banner")).toHaveCount(0);
});

test("a resume after the run left pause on its own reloads quietly", async ({ page }) => {
  await open(page, ids.paused);
  await expect(control(page, "Resume")).toBeVisible();
  await runMoved(ids.paused, "queued");

  await control(page, "Resume").click();
  await expect(state(page)).toContainText("queued");
  await expect(control(page, "Pause")).toBeVisible();
  await expect(control(page, "Resume")).toHaveCount(0);
  await expect(page.locator(".notice")).toHaveCount(0);
  await expect(page.locator(".banner")).toHaveCount(0);
});

test("with the API stopped the error shows beside the buttons, and they work once it is back", async ({
  page,
}) => {
  const sent = posts(page, "/pause");
  await open(page, ids.running);
  await expect(control(page, "Pause")).toBeVisible();
  await stopApi();

  await control(page, "Pause").click();
  await expect(page.getByRole("heading", { name: "Cannot reach the API" })).toBeVisible();
  await expect(page.locator("[data-key='control-error']")).toBeFocused();
  await expect(live(page)).toHaveText("");
  await expect(control(page, "Pause")).toBeVisible();
  await expect(control(page, "Pause")).not.toHaveAttribute("aria-disabled", "true");
  await expect(control(page, "Cancel run")).toBeVisible();
  await expectAccessible(page);

  await startApi();
  await control(page, "Pause").click();
  await expect(status(page)).toContainText("Pause requested");
  await expect(page.getByRole("heading", { name: "Cannot reach the API" })).toHaveCount(0);
  expect(sent).toHaveLength(2);
});

test("a failed Pause keeps its notice through a good poll, and the next request clears it @layout", async ({
  page,
}, info) => {
  await injectApi(page, "**/runs/*/pause", 503, {
    error: { code: "store_unavailable", message: "The store did not answer in time; try again." },
  });
  await open(page, ids.running);
  await control(page, "Pause").click();
  const heading = page.getByRole("heading", { name: "The API had an error" });
  await expect(heading).toBeVisible();

  await pollRun(page, ids.running);
  await expect(heading).toBeVisible();
  await expect(page.locator("[data-key='control-error']")).toBeFocused();
  await expect(control(page, "Pause")).toBeVisible();
  await shot(page, info, "control-notice-after-poll");

  await page.unroute("**/runs/*/pause");
  await control(page, "Pause").click();
  await expect(status(page)).toContainText("Pause requested");
  await expect(heading).toHaveCount(0);
});

test("a double tap on Pause sends one request", async ({ page }) => {
  const sent = posts(page, "/pause");
  await open(page, ids.running);
  await control(page, "Pause").dblclick();
  await expect(status(page)).toContainText("Pause requested");
  await quiesce(page);
  expect(sent).toHaveLength(1);
});

test("a double tap on Cancel run in the prompt sends one request", async ({ page }) => {
  const sent = posts(page, "/cancel");
  await open(page, ids.running);
  await control(page, "Cancel run").click();
  await confirmGroup(page).getByRole("button", { name: "Cancel run" }).dblclick();
  await expect(status(page)).toContainText("Cancel requested");
  await quiesce(page);
  expect(sent).toHaveLength(1);
});

test("a held Enter on Pause sends one request", async ({ page }) => {
  const sent = posts(page, "/pause");
  await open(page, ids.running);
  await control(page, "Pause").focus();
  await page.keyboard.down("Enter");
  for (let repeat = 0; repeat < 5; repeat += 1) await page.keyboard.down("Enter");
  await page.keyboard.up("Enter");
  await expect(status(page)).toContainText("Pause requested");
  await quiesce(page);
  expect(sent).toHaveLength(1);
});

test("a key already held does not click Cancel run in the prompt", async ({ page }) => {
  const sent = posts(page, "/cancel");
  await open(page, ids.running);
  await control(page, "Cancel run").focus();
  await page.keyboard.down("Enter");
  await expect(page.locator("[data-key='cancel-text']")).toBeFocused();
  await page.keyboard.press("Tab");
  await expect(page.locator("[data-key='cancel-confirm']")).toBeFocused();
  await page.keyboard.down("Enter");
  await page.keyboard.down("Enter");
  await page.keyboard.up("Enter");
  await quiesce(page);
  expect(sent).toHaveLength(0);
  await expect(confirmGroup(page)).toBeVisible();
});

test("the keyboard alone reaches Pause, Cancel run and the prompt, and pauses", async ({
  page,
}) => {
  await open(page, ids.running);
  await tabTo(page, "pause");
  await page.keyboard.press("Tab");
  await expect(control(page, "Cancel run")).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(page.locator("[data-key='cancel-text']")).toBeFocused();
  await page.keyboard.press("Tab");
  await expect(page.locator("[data-key='cancel-confirm']")).toBeFocused();
  await page.keyboard.press("Tab");
  await expect(page.getByRole("button", { name: "Keep running" })).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(control(page, "Cancel run")).toBeFocused();

  await page.keyboard.press("Shift+Tab");
  await expect(control(page, "Pause")).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(status(page)).toBeFocused();
  await page.keyboard.press("Tab");
  await expect(control(page, "Resume")).toBeFocused();
  await page.keyboard.press("Tab");
  await expect(control(page, "Cancel run")).toBeFocused();
});

test("a ready run is cancelled from its page @layout", async ({ page }, info) => {
  await page.clock.install();
  await open(page, ids.ready);
  await expect(state(page)).toContainText("ready");
  await expect(control(page, "Pause")).toBeVisible();
  await expect(control(page, "Cancel run")).toBeVisible();
  await expectTouchable(state(page));
  await shot(page, info, "control-10-ready");
  await expectAccessible(page);

  await control(page, "Cancel run").click();
  await confirmGroup(page).getByRole("button", { name: "Cancel run" }).click();
  await expect(status(page)).toContainText("Cancel requested");
  expect(await requestApplied(ids.ready)).toBe("cancelled");
  await advanceUntil(page, async () => (await status(page).count()) === 0);
  await expect(state(page)).toContainText("cancelled");
  await expect(state(page).getByRole("button")).toHaveCount(0);
});

test("a run waiting on a question and a queued run offer the same controls", async ({ page }) => {
  await open(page, ids.question);
  await expect(state(page)).toContainText("question");
  await expect(control(page, "Pause")).toBeVisible();
  await expect(control(page, "Cancel run")).toBeVisible();
  for (const finished of [ids.pullRequest, ids.failed, ids.cancelled]) {
    await page.goto(`/runs/${finished}`);
    await expect(state(page)).toBeVisible();
    await expect(state(page).getByRole("button")).toHaveCount(0);
  }
});
