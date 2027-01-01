import {
  addFinished,
  seedDamagedRun,
  seedDefault,
  seedEmpty,
  seedGaveUp,
  seedLive,
  seedPaged,
  seedWide,
  urls,
  workerIs,
} from "./backend.ts";
import { advanceUntil, expect, expectAccessible, quiesce, shot, signIn, test } from "./helpers.ts";

test("runs are grouped as needs you, active, finished, each with a text label @layout", async ({
  page,
}, info) => {
  await seedDefault();
  await signIn(page);
  const headings = page.locator(".group h2");
  await expect(headings).toHaveText(["Needs you", "Active", "Finished"]);

  const needs = page.locator("section", { has: page.getByRole("heading", { name: "Needs you" }) });
  await expect(needs.locator(".run-card")).toHaveCount(3);
  await expect(needs).toContainText("question");
  await expect(needs).toContainText("ready to publish");
  await expect(needs.locator(".run-card", { hasText: "durations-parse" })).toContainText(
    "This run failed. Open it to see why.",
  );

  const active = page.locator("section", { has: page.getByRole("heading", { name: "Active" }) });
  await expect(active.locator(".run-card")).toHaveCount(1);
  await expect(active).toContainText("running");

  const finished = page.locator("section", {
    has: page.getByRole("heading", { name: "Finished" }),
  });
  await expect(finished.locator(".run-card")).toHaveCount(2);
  await expect(finished).toContainText("pull request");
  await expect(finished).toContainText("cancelled");

  const card = page.locator(".run-card", { hasText: "store-seam" });
  await expect(card).toContainText("OWNER/REPO");
  await expect(card).toContainText("$6.00 run budget");
  await expect(card).toContainText("deadline in");
  await expect(page.getByRole("button", { name: /open pull request/i })).toHaveCount(0);
  await shot(page, info, "runs");
  await expectAccessible(page);
});

test("a failure older than three days is filed under finished", async ({ page }) => {
  const ids = await seedDefault();
  await page.clock.setFixedTime(Date.now() + 4 * 86_400_000);
  await signIn(page);
  const finished = page.locator("section", {
    has: page.getByRole("heading", { name: "Finished" }),
  });
  const failed = finished.locator(`[data-key="run:${ids.failed}"]`);
  await expect(failed).toContainText("failed");
  await expect(failed.locator(".run-blocker")).toHaveCount(0);
});

test("a run that just ended incomplete is in needs you @layout", async ({ page }, info) => {
  const ids = await seedGaveUp();
  await signIn(page);
  const needs = page.locator("section", { has: page.getByRole("heading", { name: "Needs you" }) });
  const card = needs.locator(`[data-key="run:${ids.gaveUp}"]`);
  await expect(card.locator(".run-blocker")).toHaveText(
    "This run ended incomplete. Open it to see why.",
  );
  await page.getByRole("button", { name: "Needs you" }).click();
  await expect(card).toBeVisible();
  await shot(page, info, "runs-gave-up");
});

test("a running run's card says the spend its page says @layout", async ({ page }, info) => {
  const run = await seedLive();
  await signIn(page);
  const card = page.locator(`[data-key="run:${run}"]`);
  // Three attempts at $0.42 each, one of them no longer being written about.
  const spent = "Spent at least $1.26 of the $6.00 budget so far.";
  await expect(card).toContainText(spent);
  await shot(page, info, "runs-live-spend");
  await expectAccessible(page);
  await card.click();
  await expect(page.locator('[data-key="say-spent"]')).toHaveText(spent);
  await shot(page, info, "run-live-spend");
});

test("a card shows task counts and settled spend from its summary", async ({ page }, info) => {
  const ids = await seedDefault();
  await signIn(page);
  const ready = page.locator(`[data-key="run:${ids.publishing}"]`);
  await expect(ready).toContainText("3 of 3 tasks accepted");
  await expect(ready).toContainText("$0.08 of $6.00");
  await expect(ready).not.toContainText("run budget");
  await expect(ready.locator(".run-blocker")).toContainText("Ready to publish");
  const landed = page.locator(`[data-key="run:${ids.pullRequest}"]`);
  await expect(landed).toContainText("3 of 3 tasks accepted");
  await expect(landed).toContainText("$0.08 of $6.00");
  await expect(landed.locator(".run-blocker")).toHaveCount(0);
  await shot(page, info, "runs-summaries");
});

test("a run waiting on an answer in needs you says how many questions and on which task, whole", async ({
  page,
}, info) => {
  const ids = await seedDefault();
  await signIn(page);
  const needs = page.locator("section", { has: page.getByRole("heading", { name: "Needs you" }) });
  const blocked = needs.locator(`[data-key="run:${ids.question}"]`);
  await expect(blocked).toContainText("1 of 3 tasks accepted, 1 blocked, 1 waiting");
  const sentence = blocked.locator(".run-blocker");
  await expect(sentence).toHaveText("1 question waits for your answer, on api.");
  await expect(sentence).not.toHaveAttribute("title", /./);
  const whole = await sentence.evaluate((el) => el.scrollHeight <= el.clientHeight + 1);
  expect(whole).toBe(true);
  await expect(blocked.locator(".bar")).toHaveAttribute("aria-hidden", "true");
  await expect(blocked.locator("[role]")).toHaveCount(0);
  await shot(page, info, "runs-blocked");
  await expectAccessible(page);
});

test("a run with no summary is the card it always was", async ({ page }) => {
  const ids = await seedDefault();
  await signIn(page);
  const running = page.locator(`[data-key="run:${ids.running}"]`);
  await expect(running).toContainText("$6.00 run budget");
  await expect(running.locator(":scope > *")).toHaveCount(3);
  await expect(running.locator(".counts, .run-blocker, .bar")).toHaveCount(0);
  await expect(running).not.toContainText(/\$0\.00|tasks accepted|n\/a|unknown/i);
  const failed = page.locator(`[data-key="run:${ids.failed}"]`);
  await expect(failed.locator(":scope > *")).toHaveCount(4);
  await expect(failed).toContainText("$6.00 run budget");
});

test("a list of runs that all lack a summary has no accessibility violations", async ({ page }) => {
  await seedEmpty();
  await addFinished(3);
  await signIn(page);
  await expect(page.locator(".run-card")).toHaveCount(3);
  await expect(page.locator(".counts, .run-blocker, .bar")).toHaveCount(0);
  await expectAccessible(page);
});

test("a long unbroken project name and blocker wrap without sideways scrolling @layout", async ({
  page,
}, info) => {
  const ids = await seedWide();
  await page.clock.setFixedTime(Date.now() + 4 * 86_400_000);
  await signIn(page);
  const card = page.locator(`[data-key="run:${ids.wide}"]`);
  await expect(card.locator(".run-blocker")).toContainText("xxxxxxxxxxxxxxxxxxxxxxxx");
  const overflow = await page.evaluate(() => {
    const root = document.documentElement;
    return { wide: root.scrollWidth - root.clientWidth, view: root.clientWidth };
  });
  expect(overflow.wide).toBeLessThanOrEqual(0);
  const box = await card.boundingBox();
  expect((box?.x ?? 0) + (box?.width ?? 0)).toBeLessThanOrEqual(overflow.view);
  const inside = await card.locator("span").evaluateAll(
    (spans, edge) => {
      return spans.every((span) => span.getBoundingClientRect().right <= edge + 1);
    },
    (box?.x ?? 0) + (box?.width ?? 0),
  );
  expect(inside).toBe(true);
  await shot(page, info, "runs-long-blocker");
});

test("the filter chips narrow the list", async ({ page }) => {
  await seedDefault();
  await signIn(page);
  await page.getByRole("button", { name: "Active", exact: true }).click();
  await expect(page.locator(".run-card")).toHaveCount(1);
  await expect(page.getByRole("button", { name: "Active", exact: true })).toHaveAttribute(
    "aria-pressed",
    "true",
  );
  await page.getByRole("button", { name: "Finished", exact: true }).click();
  await expect(page.locator(".run-card")).toHaveCount(2);
  await page.getByRole("button", { name: "Needs you", exact: true }).click();
  await expect(page.locator(".run-card")).toHaveCount(3);
  await page.getByRole("button", { name: "All", exact: true }).click();
  await expect(page.locator(".run-card")).toHaveCount(6);
});

test("older runs load a page at a time with the cursor", async ({ page }, info) => {
  const ids = await seedPaged();
  await signIn(page);
  await expect(page.locator(".run-card")).toHaveCount(50);
  const more = page.getByRole("button", { name: "Load older runs" });
  await expect(more).toBeVisible();
  await more.scrollIntoViewIfNeeded();
  await shot(page, info, "runs-paging");
  await more.click();
  await expect(page.locator(".run-card")).toHaveCount(66);
  await expect(more).toHaveCount(0);
  const oldest = ids.archive.at(-1) ?? "";
  await expect(page.locator(`[data-key="run:${oldest}"]`)).toHaveCount(1);
});

test("a new run shows up on the next poll without a reload", async ({ page }) => {
  await seedDefault();
  await page.clock.install();
  await signIn(page);
  await expect(page.locator(".run-card")).toHaveCount(6);
  await addFinished(1);
  await advanceUntil(page, async () => (await page.locator(".run-card").count()) === 7);
});

test("polling pauses while the page is hidden and resumes when it is shown", async ({ page }) => {
  await seedDefault();
  await page.clock.install();
  await signIn(page);
  let runsRequests = 0;
  page.on("request", (request) => {
    if (new URL(request.url()).pathname === "/runs") runsRequests += 1;
  });
  await page.evaluate(() => {
    Object.defineProperty(document, "hidden", { configurable: true, value: true });
    document.dispatchEvent(new Event("visibilitychange"));
  });
  await page.clock.fastForward(120_000);
  await quiesce(page);
  expect(runsRequests).toBe(0);
  await page.evaluate(() => {
    Object.defineProperty(document, "hidden", { configurable: true, value: false });
    document.dispatchEvent(new Event("visibilitychange"));
  });
  await expect.poll(() => runsRequests).toBe(1);
});

test("a poll leaves keyboard focus where it was, with or without new data", async ({ page }) => {
  await seedDefault();
  await page.clock.install();
  await signIn(page);
  const second = page.locator(".run-card").nth(1);
  await second.focus();
  const key = await second.getAttribute("data-key");
  const focused = (): Promise<string | null> =>
    page.evaluate(() => document.activeElement?.getAttribute("data-key") ?? null);
  expect(await focused()).toBe(key);

  const answered = page.waitForResponse((r) => new URL(r.url()).pathname === "/runs");
  await page.clock.fastForward(16_000);
  await answered;
  await quiesce(page);
  expect(await focused()).toBe(key);

  await addFinished(1);
  await advanceUntil(page, async () => (await page.locator(".run-card").count()) === 7);
  expect(await focused()).toBe(key);
});

test("touch targets are at least 44 px @layout", async ({ page }) => {
  await seedDefault();
  await signIn(page);
  await expect(page.locator("a.run-card")).toHaveCount(6);
  const targets = page.locator("button, a.run-card, nav a");
  const count = await targets.count();
  expect(count).toBeGreaterThan(8);
  for (let i = 0; i < count; i += 1) {
    const box = await targets.nth(i).boundingBox();
    expect(box?.height ?? 0, `target ${i}`).toBeGreaterThanOrEqual(44);
    expect(box?.width ?? 0, `target ${i}`).toBeGreaterThanOrEqual(44);
  }
});

test("a run card opens its detail and the back link returns", async ({ page }) => {
  const ids = await seedDefault();
  await signIn(page);
  await page.locator(".run-card", { hasText: "store-seam" }).click();
  await expect(page).toHaveURL(new RegExp(`/runs/${ids.running}$`));
  await expect(page.getByRole("heading", { name: "store-seam", level: 1 })).toBeVisible();
  await page.getByRole("link", { name: /Runs/ }).first().click();
  await expect(page).toHaveURL(/\/$/);
  await expect(page.locator(".run-card")).toHaveCount(6);
});

test("the keyboard reaches a run card and opens it", async ({ page }) => {
  await seedDefault();
  await signIn(page);
  await page.locator(".run-card").first().focus();
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(/\/runs\//);
});

test("the list draws when the runs answer, without waiting for the worker", async ({
  page,
}, info) => {
  await seedDefault();
  let release: () => void = () => undefined;
  const held = new Promise<void>((resolve) => {
    release = resolve;
  });
  await page.route(`${urls.api}/worker*`, async (route) => {
    await held;
    await route.continue();
  });
  await signIn(page);
  await expect(page.locator(".run-card")).toHaveCount(6);
  await expect(page.getByText("Loading runs")).toHaveCount(0);
  await shot(page, info, "runs-before-worker");
  release();
});

test("coming back to the list shows the last one while the refresh is in flight", async ({
  page,
}, info) => {
  await seedDefault();
  await signIn(page);
  await expect(page.locator(".run-card")).toHaveCount(6);
  await page
    .getByRole("navigation", { name: "Primary" })
    .getByRole("link", { name: "Budget" })
    .click();
  await expect(page.getByRole("heading", { name: "Budget", level: 1 })).toBeVisible();
  let release: () => void = () => undefined;
  const held = new Promise<void>((resolve) => {
    release = resolve;
  });
  await page.route(`${urls.api}/runs?*`, async (route) => {
    await held;
    await route.continue();
  });
  await page
    .getByRole("navigation", { name: "Primary" })
    .getByRole("link", { name: "Runs" })
    .click();
  await expect(page.locator(".run-card")).toHaveCount(6);
  await expect(page.getByText("Loading runs")).toHaveCount(0);
  await shot(page, info, "runs-back-while-refreshing");
  release();
  await expect(page.locator(".run-card")).toHaveCount(6);
});

test("coming back to the list does not draw the worker line from the last visit as current", async ({
  page,
}, info) => {
  await seedDefault();
  await workerIs({ state: "working", step: "carry" });
  await signIn(page);
  const line = page.locator(".worker-line");
  await expect(line).toHaveText("Worker is running: working on a run");
  const nav = page.getByRole("navigation", { name: "Primary" });
  await nav.getByRole("link", { name: "Budget" }).click();
  await expect(page.getByRole("heading", { name: "Budget", level: 1 })).toBeVisible();
  let release: () => void = () => undefined;
  const held = new Promise<void>((resolve) => {
    release = resolve;
  });
  await page.route(`${urls.api}/worker*`, async (route) => {
    await held;
    await route.continue();
  });
  await nav.getByRole("link", { name: "Runs" }).click();
  await expect(page.locator(".run-card")).toHaveCount(6);
  await expect(page.getByText("updated just now")).toBeVisible();
  await expect(page.locator(".worker-note")).toHaveCount(0);
  await shot(page, info, "runs-back-worker-pending");
  release();
  await expect(line).toHaveText("Worker is running: working on a run");
});

test("a worker status that never arrives leaves no worker line after coming back", async ({
  page,
}) => {
  await seedDefault();
  await workerIs({ state: "working", step: "carry" });
  await signIn(page);
  await expect(page.locator(".worker-line")).toHaveText("Worker is running: working on a run");
  const nav = page.getByRole("navigation", { name: "Primary" });
  await nav.getByRole("link", { name: "Budget" }).click();
  await expect(page.getByRole("heading", { name: "Budget", level: 1 })).toBeVisible();
  let fail: () => void = () => undefined;
  const held = new Promise<void>((resolve) => {
    fail = resolve;
  });
  await page.route(`${urls.api}/worker*`, async (route) => {
    await held;
    await route.abort();
  });
  await nav.getByRole("link", { name: "Runs" }).click();
  await expect(page.locator(".run-card")).toHaveCount(6);
  await expect(page.locator(".worker-note")).toHaveCount(0);
  fail();
  await quiesce(page);
  await expect(page.locator(".worker-note")).toHaveCount(0);
});

test("a damaged run shows in my list, marked as damaged, beside the runs that load @layout", async ({
  page,
}, info) => {
  const ids = await seedDamagedRun();
  await signIn(page);
  const damaged = page.locator("section", { has: page.getByRole("heading", { name: "Damaged" }) });
  const card = damaged.locator(`[data-key="damaged:${ids.failed}"]`);
  await expect(card).toHaveCount(1);
  await expect(card).toContainText(ids.failed);
  await expect(card).toContainText("damaged");
  await expect(card).toContainText("Relay can't read the saved state of this run");
  await expect(card).not.toHaveAttribute("href", /./);
  await expect(page.locator(`[data-key="run:${ids.failed}"]`)).toHaveCount(0);
  await expect(page.locator(".run-card")).toHaveCount(6);
  const overflow = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  );
  expect(overflow).toBeLessThanOrEqual(0);
  await shot(page, info, "runs-damaged");
  await expectAccessible(page);
});
