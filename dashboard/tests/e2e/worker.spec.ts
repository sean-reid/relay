import type { Locator, Page } from "@playwright/test";
import { seedDefault, seedEmpty, seedPublish, workerIs, type WorkerSetting } from "./backend.ts";
import { expectNoSideScroll } from "./control-parts.ts";
import {
  advanceUntil,
  expect,
  expectAccessible,
  injectApi,
  quiesce,
  shot,
  signIn,
  test,
} from "./helpers.ts";

const CLOCK = "\\d{2}:\\d{2}";
const line = (page: Page): Locator => page.locator(".worker-line");
const note = (page: Page): Locator => page.locator(".worker-note");

interface Box {
  x: number;
  y: number;
  width: number;
  height: number;
}

async function box(locator: Locator): Promise<Box> {
  const found = await locator.boundingBox();
  if (found === null) throw new Error("the element is not on screen");
  return found;
}

const FIVE_MINUTES = "Worker is asleep. It starts within about five minutes.";

const STATES: [string, WorkerSetting, RegExp][] = [
  ["working", { state: "working", step: "carry" }, /^Worker is running: working on a run$/],
  ["asleep-idle", { state: "asleep" }, /^Worker is asleep: nothing to do$/],
  [
    "asleep-until",
    { state: "asleep", wakeInMinutes: 90 },
    new RegExp(`^Worker is asleep until .*${CLOCK}$`),
  ],
  [
    "asleep-month",
    { state: "asleep", reason: "month" },
    /^Worker is asleep until the month turns$/,
  ],
  ["asleep-owner", { state: "asleep", reason: "owner" }, /^Worker is asleep until you act$/],
  [
    "starting",
    { state: "starting", requestedMinutesAgo: 3 },
    new RegExp(`^Worker is starting\\. It was asked at .*${CLOCK}\\.$`),
  ],
  [
    "starting-late",
    { state: "starting", requestedMinutesAgo: 25 },
    new RegExp(`^Worker is late to start\\. It was asked at .*${CLOCK}\\.$`),
  ],
  [
    "asleep-due",
    { state: "asleep", wakeInMinutes: -2 },
    new RegExp(`^Worker is asleep\\. Its start is due at .*${CLOCK}$`),
  ],
  [
    "asleep-overdue",
    { state: "asleep", wakeInMinutes: -30 },
    new RegExp(`^Worker is asleep\\. Its start at .*${CLOCK} is overdue$`),
  ],
  [
    "powering-off",
    { state: "asleep", sleptMinutesAgo: 2, lateBeat: true },
    /^Worker is asleep: nothing to do$/,
  ],
  ["silent", { state: "silent" }, new RegExp(`^Worker has not answered since .*${CLOCK}$`)],
  [
    "alert",
    { state: "silent", alert: "no_heartbeat" },
    new RegExp(
      `^Worker has not answered since .*${CLOCK}\\. The worker stopped reporting and an alert was raised at .*${CLOCK}\\.$`,
    ),
  ],
];

test.describe("with no run to start", () => {
  test.beforeEach(async () => {
    await seedEmpty();
  });

  for (const [name, setting, text] of STATES) {
    test(`the worker line for ${name} reads right and passes the accessibility scan`, async ({
      page,
    }) => {
      await workerIs(setting);
      await signIn(page);
      await expect(note(page)).toHaveText(text);
      await expect(line(page)).toHaveAttribute("role", "status");
      await expect(line(page)).toHaveAttribute("aria-live", "polite");
      await expectAccessible(page);
    });
  }

  test("a worker that never ran, and a failed read, show no line and no error", async ({
    page,
  }) => {
    await workerIs({ state: "none" });
    await signIn(page);
    await expect(page.getByRole("heading", { level: 1, name: "Runs" })).toBeVisible();
    await expect(note(page)).toHaveCount(0);
    expect((await box(line(page))).height).toBe(0);

    await workerIs({ state: "working" });
    await injectApi(page, (url) => url.pathname === "/worker", 500, {
      error: { code: "store_unavailable", message: "The store did not answer." },
    });
    await page.reload();
    await expect(page.getByRole("heading", { level: 1, name: "Runs" })).toBeVisible();
    await expect(page.getByText("No runs yet")).toBeVisible();
    await expect(note(page)).toHaveCount(0);
    await expect(page.locator(".banner")).toHaveCount(0);
    await expect(page.getByRole("alert")).toHaveCount(0);
  });

  test("the line follows the worker on the page's own poll", async ({ page }) => {
    await workerIs({ state: "working" });
    await page.clock.install();
    await signIn(page);
    await expect(note(page)).toHaveText("Worker is running");
    await workerIs({ state: "asleep", reason: "month" });
    await advanceUntil(
      page,
      async () => (await note(page).textContent()) === "Worker is asleep until the month turns",
    );
    await workerIs({ state: "none" });
    await advanceUntil(page, async () => (await note(page).count()) === 0);
  });

  test("an unchanged line is not written again, so a screen reader does not repeat it", async ({
    page,
  }) => {
    await workerIs({ state: "silent" });
    await page.clock.install();
    await signIn(page);
    await expect(note(page)).toBeVisible();
    await page.evaluate(() => {
      const target = document.querySelector(".worker-line");
      const seen: number[] = [];
      Object.assign(window, { workerWrites: seen });
      new MutationObserver((records) => seen.push(records.length)).observe(target as Node, {
        childList: true,
        characterData: true,
        subtree: true,
      });
    });
    for (let poll = 0; poll < 2; poll += 1) {
      const answered = page.waitForResponse((r) => new URL(r.url()).pathname === "/worker");
      await page.clock.fastForward(16_000);
      await answered;
      await quiesce(page);
    }
    expect(
      await page.evaluate(() => (window as unknown as { workerWrites: number[] }).workerWrites),
    ).toEqual([]);
  });

  test("the line sits between the store bar and the chips and leaves the header where it was @layout", async ({
    page,
  }) => {
    const header = async (): Promise<Box[]> => [
      await box(page.getByRole("heading", { level: 1 })),
      await box(page.getByRole("button", { name: "Sign out" })),
      await box(page.getByRole("button", { name: "Pause all", exact: true })),
      await box(page.locator(".store-bar")),
    ];
    await workerIs({ state: "none" });
    await signIn(page);
    await expect(page.getByText("Nothing is paused")).toBeVisible();
    const bare = await header();
    const chipsBare = await box(page.getByRole("button", { name: "All", exact: true }));

    await workerIs({ state: "silent", alert: "start_failed" });
    await page.reload();
    await expect(note(page)).toBeVisible();
    expect(await header()).toEqual(bare);

    for (const width of [320, page.viewportSize()?.width ?? 375]) {
      await page.setViewportSize({ width, height: 812 });
      const shown = await box(note(page));
      const store = await box(page.locator(".store-bar"));
      const chips = await box(page.getByRole("button", { name: "All", exact: true }));
      const main = await box(page.locator(".main"));
      expect(shown.y).toBeGreaterThanOrEqual(store.y + store.height);
      expect(chips.y).toBeGreaterThanOrEqual(shown.y + shown.height);
      expect(shown.x).toBeGreaterThanOrEqual(main.x);
      expect(shown.x + shown.width).toBeLessThanOrEqual(main.x + main.width);
      await expectNoSideScroll(page);
    }
    expect(chipsBare.height).toBeGreaterThanOrEqual(44);
  });

  test("a month hold keeps the store bar and adds the line under it @layout", async ({ page }) => {
    await workerIs({ state: "asleep", reason: "month" });
    await signIn(page);
    await expect(page.getByText("The model spending limit")).toBeVisible();
    await expect(note(page)).toHaveText("Worker is asleep until the month turns");
    const bar = await box(page.locator(".store-bar"));
    const shown = await box(note(page));
    expect(shown.y).toBeGreaterThanOrEqual(bar.y + bar.height);
    await expectNoSideScroll(page);
  });

  test("every state, in both themes, is photographed @layout", async ({ page }, info) => {
    await signIn(page);
    for (const theme of ["light", "dark"] as const) {
      await page.emulateMedia({ colorScheme: theme });
      for (const [name, setting, text] of STATES) {
        await seedEmpty();
        await workerIs(setting);
        await page.reload();
        await expect(note(page)).toHaveText(text);
        await expectAccessible(page);
        await shot(page, info, `worker-${name}-${theme}`);
      }
    }
  });
});

test.describe("with runs waiting", () => {
  test("a run that came after the worker slept says when it starts @layout", async ({
    page,
  }, info) => {
    await seedPublish();
    await workerIs({ state: "asleep", sleptMinutesAgo: 60 });
    await signIn(page);
    await expect(page.locator(".run-card").first()).toBeVisible();
    await expect(note(page)).toHaveText(FIVE_MINUTES);
    await expectAccessible(page);
    await shot(page, info, "worker-asleep-run-waiting-light");
    await page.emulateMedia({ colorScheme: "dark" });
    await expectAccessible(page);
    await shot(page, info, "worker-asleep-run-waiting-dark");
  });

  test("a run the worker already knew about does not promise a start or read as nothing to do @layout", async ({
    page,
  }, info) => {
    await seedPublish();
    await workerIs({ state: "asleep", sleptMinutesAgo: 0.1 });
    await signIn(page);
    await expect(page.locator(".run-card").first()).toBeVisible();
    await expect(note(page)).toHaveText("Worker is asleep. A waiting run has no start time");
    await shot(page, info, "worker-asleep-run-before-sleep-light");
  });

  test("the line for a month hold stays, whatever waits", async ({ page }) => {
    await seedPublish();
    await workerIs({ state: "asleep", reason: "month", sleptMinutesAgo: 60 });
    await signIn(page);
    await expect(note(page)).toHaveText("Worker is asleep until the month turns");
  });
});

test.describe("with slots running", () => {
  test("two steps in slots and a run waiting for a slot are listed and link to their runs @layout", async ({
    page,
  }, info) => {
    const ids = await seedDefault();
    await workerIs({
      state: "working",
      step: "carry",
      slots: [
        { run: ids.publishing, minutesAgo: 90, limitMinutes: 30 },
        { run: ids.running, minutesAgo: 12, limitMinutes: 60 },
      ],
      waiting: [{ run: ids.question, reason: "waiting for a slot: 2 running, none ahead" }],
    });
    await signIn(page);
    const rows = page.locator("a.slot");
    await expect(rows).toHaveCount(3);
    await expect(note(page)).toHaveText("Worker is running: working on 2 runs");
    await expect(rows.nth(0)).toContainText(ids.publishing.slice(0, 8));
    await expect(rows.nth(0)).toContainText("past its 30 min limit");
    await expect(rows.nth(0)).toHaveClass(/warn/);
    await expect(rows.nth(1)).toContainText(` \u00b7 ${ids.running.slice(0, 8)}`);
    await expect(rows.nth(1)).toContainText("attempt running 12 min of 1 h");
    await expect(rows.nth(2)).toContainText("waiting for a slot: 2 running, none ahead");
    for (let index = 0; index < 3; index += 1) {
      expect((await box(rows.nth(index))).height).toBeGreaterThanOrEqual(44);
    }
    await expectNoSideScroll(page);
    await expectAccessible(page);
    await shot(page, info, "worker-slots-light");
    await page.emulateMedia({ colorScheme: "dark" });
    await expectAccessible(page);
    await shot(page, info, "worker-slots-dark");
    await rows.nth(1).click();
    await expect(page).toHaveURL(new RegExp(`/runs/${ids.running}$`));
  });

  test("two steps of one run and a waiting task are listed by task @layout", async ({
    page,
  }, info) => {
    const ids = await seedDefault();
    await workerIs({
      state: "working",
      step: "carry",
      slots: [
        { run: ids.running, minutesAgo: 12, limitMinutes: 60 },
        { run: ids.running, task: "parse", minutesAgo: 5, limitMinutes: 60 },
      ],
      waiting: [
        { run: ids.running, task: "lint", reason: "waiting for a slot: 2 running, none ahead" },
      ],
    });
    await signIn(page);
    const rows = page.locator("a.slot");
    await expect(rows).toHaveCount(3);
    await expect(page.getByText("Worker is running: working on a run")).toBeVisible();
    await expect(rows.nth(0)).not.toContainText("parse");
    await expect(rows.nth(1)).toContainText(` \u00b7 ${ids.running.slice(0, 8)} \u00b7 parse`);
    await expect(rows.nth(2)).toContainText(` \u00b7 ${ids.running.slice(0, 8)} \u00b7 lint`);
    for (let index = 0; index < 3; index += 1) {
      expect((await box(rows.nth(index))).height).toBeGreaterThanOrEqual(44);
    }
    await expectNoSideScroll(page);
    await expectAccessible(page);
    await shot(page, info, "worker-slots-tasks");
  });

  test("long task ids that share a start are shown whole @layout", async ({ page }, info) => {
    const ids = await seedDefault();
    const prefix = "parse-every-nested-duration-grammar-rule-";
    const tasks = [`${prefix}for-weeks`, `${prefix}for-months`];
    await workerIs({
      state: "working",
      step: "carry",
      slots: tasks.map((task) => ({
        run: ids.running,
        task,
        minutesAgo: 5,
        limitMinutes: 60,
      })),
    });
    await signIn(page);
    const titles = page.locator("a.slot .slot-title");
    await expect(titles).toHaveCount(2);
    for (const [index, task] of tasks.entries()) {
      const title = titles.nth(index);
      await expect(title).toContainText(task);
      expect(await title.evaluate((el) => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(0);
    }
    await expectNoSideScroll(page);
    await expectAccessible(page);
    await shot(page, info, "worker-slots-long-tasks");
  });

  test("a worker with no slots lists nothing", async ({ page }) => {
    await seedDefault();
    await workerIs({ state: "working", step: "carry" });
    await signIn(page);
    await expect(note(page)).toHaveText("Worker is running: working on a run");
    await expect(page.locator("a.slot")).toHaveCount(0);
  });
});
