import { addFinished, seedDefault, seedPaged, seedSummary } from "./backend.ts";
import { advanceUntil, expect, expectAccessible, quiesce, shot, signIn, test } from "./helpers.ts";

test("runs are grouped as needs you, active, finished, each with a text label", async ({
  page,
}, info) => {
  await seedDefault();
  await signIn(page);
  const headings = page.locator(".group h2");
  await expect(headings).toHaveText(["Needs you", "Active", "Finished"]);

  const needs = page.locator("section", { has: page.getByRole("heading", { name: "Needs you" }) });
  await expect(needs.locator(".run-card")).toHaveCount(2);
  await expect(needs).toContainText("question");
  await expect(needs).toContainText("ready to publish");

  const active = page.locator("section", { has: page.getByRole("heading", { name: "Active" }) });
  await expect(active.locator(".run-card")).toHaveCount(1);
  await expect(active).toContainText("running");

  const finished = page.locator("section", {
    has: page.getByRole("heading", { name: "Finished" }),
  });
  await expect(finished.locator(".run-card")).toHaveCount(3);
  await expect(finished).toContainText("pull request");
  await expect(finished).toContainText("failed");
  await expect(finished).toContainText("cancelled");

  const card = page.locator(".run-card", { hasText: "store-seam" });
  await expect(card).toContainText("OWNER/REPO");
  await expect(card).toContainText("$6.00 run budget");
  await expect(card).toContainText("deadline in");
  await expect(page.getByRole("button", { name: /open pull request/i })).toHaveCount(0);
  await shot(page, info, "runs");
  await expectAccessible(page);
});

test("a card shows task counts and settled spend from its summary", async ({ page }, info) => {
  const ids = await seedDefault();
  await signIn(page);
  const ready = page.locator(`[data-key="run:${ids.publishing}"]`);
  await expect(ready).toContainText("3 of 3 tasks accepted");
  await expect(ready).toContainText("$0.0792 of $6.00");
  await expect(ready).not.toContainText("run budget");
  await expect(ready.locator(".run-blocker")).toContainText("Ready to publish");
  const landed = page.locator(`[data-key="run:${ids.pullRequest}"]`);
  await expect(landed).toContainText("3 of 3 tasks accepted");
  await expect(landed).toContainText("$0.0792 of $6.00");
  await expect(landed.locator(".run-blocker")).toHaveCount(0);
  await shot(page, info, "runs-summaries");
});

test("a blocked run in needs you says which task and why", async ({ page }, info) => {
  const ids = await seedDefault();
  await signIn(page);
  const needs = page.locator("section", { has: page.getByRole("heading", { name: "Needs you" }) });
  const blocked = needs.locator(`[data-key="run:${ids.question}"]`);
  await expect(blocked).toContainText("1 of 3 tasks accepted · 1 blocked");
  await expect(blocked.locator(".run-blocker")).toContainText(
    "api blocked, latest reason: the worker needs the owner: the brief and the protected tests disagree",
  );
  const box = await blocked.boundingBox();
  expect(box?.height ?? 0).toBeGreaterThanOrEqual(44);
  await shot(page, info, "runs-blocked");
  await expectAccessible(page);
});

test("a run with no summary shows no counts and no placeholder", async ({ page }) => {
  const ids = await seedDefault();
  await signIn(page);
  const running = page.locator(`[data-key="run:${ids.running}"]`);
  await expect(running).toContainText("$6.00 run budget");
  await expect(running.locator(".counts")).toHaveText("");
  await expect(running.locator(".run-blocker")).toHaveCount(0);
  const failed = page.locator(`[data-key="run:${ids.failed}"]`);
  await expect(failed).toContainText("$6.00 run budget");
  await expect(failed.locator(".counts, .run-blocker")).toHaveCount(0);
  await expect(running).not.toContainText(/\$0\.0000|tasks accepted|n\/a|unknown/i);
});

test("a summary arriving on a poll does not move the cards", async ({ page }) => {
  const ids = await seedDefault();
  await page.clock.install();
  await signIn(page);
  const running = page.locator(`[data-key="run:${ids.running}"]`);
  const after = page.locator(`[data-key="run:${ids.failed}"]`);
  await expect(running).toContainText("run budget");
  const before = { card: await running.boundingBox(), next: await after.boundingBox() };
  await seedSummary(ids.running, { accepted: 1, running: 1 }, "0.0250", null);
  await advanceUntil(page, async () => (await running.textContent())?.includes("1 of 2") ?? false);
  await expect(running).toContainText("$0.0250 of $6.00");
  const now = { card: await running.boundingBox(), next: await after.boundingBox() };
  expect(now.card?.height).toBe(before.card?.height);
  expect(now.next?.y).toBe(before.next?.y);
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

test("touch targets are at least 44 px", async ({ page }) => {
  await seedDefault();
  await signIn(page);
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
