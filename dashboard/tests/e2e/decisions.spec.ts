import { seedDecisions, seedDefault, seedEmpty, seedSpend, urls } from "./backend.ts";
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

const DECISIONS = `${urls.api}/decisions*`;

test("attempts are cards, newest first, with what was chosen and what it cost", async ({
  page,
  request,
}, info) => {
  await seedSpend();
  const bearer = bearerOf(page, urls.api);
  await signIn(page, "/decisions");
  await expect(page.getByRole("heading", { name: "Decisions", level: 1 })).toBeVisible();
  const second = page
    .locator(".decision")
    .filter({ hasText: "durations-retry" })
    .filter({ hasText: "api · attempt 2" });
  await expect(second).toContainText("accepted");
  await expect(second).toContainText("Route policy");
  await expect(second).toContainText("standard-code@1");
  await expect(second).toContainText("sonnet · medium");
  await expect(second).toContainText("static table");
  await expect(second).toContainText("$0.0310 · 5 turns");
  const keys = await page
    .locator(".decision")
    .evaluateAll((cards) => cards.map((card) => card.getAttribute("data-key")));
  expect(keys.length).toBeGreaterThan(8);
  const listed = await request.get(`${urls.api}/decisions`, {
    headers: { Authorization: await bearer },
  });
  const items = (
    (await listed.json()) as { items: { run_id: string; attempt_id: string; at: string }[] }
  ).items;
  expect(keys).toEqual(items.map((item) => `decision:${item.run_id}/${item.attempt_id}`));
  const stamps = items.map((item) => Date.parse(item.at));
  expect([...stamps].sort((a, b) => b - a)).toEqual(stamps);
  for (const scheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await shot(page, info, `decisions-${scheme}`);
    await expectAccessible(page);
  }
});

test("a rejected attempt says so in words and shows why", async ({ page }) => {
  await seedSpend();
  await signIn(page, "/decisions");
  const first = page
    .locator(".decision")
    .filter({ hasText: "durations-retry" })
    .filter({ hasText: "api · attempt 1" });
  await expect(first.locator(".pill")).toHaveText("rejected");
  await expect(first).toContainText("haiku · low");
  await expect(first).toContainText("api-has-reach");
});

test("an attempt with no evidence says so instead of guessing a model", async ({ page }) => {
  await seedDefault();
  await signIn(page, "/decisions");
  const bare = page
    .locator(".decision")
    .filter({ hasText: "iso-durations" })
    .filter({ hasText: "cli · attempt 1" })
    .first();
  await expect(bare).toContainText("no evidence kept");
  await expect(bare).toContainText("none recorded");
  await expect(bare).toContainText("standard-code@1");
});

test("the Rejected chip narrows the list and All brings it back", async ({ page }, info) => {
  await seedSpend();
  await signIn(page, "/decisions");
  await expect(page.locator(".decision").first()).toBeVisible();
  const all = await page.locator(".decision").count();
  const rejected = page.getByRole("button", { name: "Rejected", exact: true });
  await rejected.click();
  await expect(rejected).toHaveAttribute("aria-pressed", "true");
  const kept = page.locator(".decision");
  expect(await kept.count()).toBeLessThan(all);
  for (const text of await kept.locator(".pill").allTextContents()) expect(text).toBe("rejected");
  await shot(page, info, "decisions-rejected");
  await expect(page.getByRole("button", { name: "Overrides" })).toHaveCount(0);
  await page.getByRole("button", { name: "All", exact: true }).click();
  await expect(page.locator(".decision")).toHaveCount(all);
});

test("a card opens that run's detail", async ({ page }) => {
  const ids = await seedSpend();
  await signIn(page, "/decisions");
  await page.locator(".decision").filter({ hasText: "durations-retry" }).first().click();
  await expect(page).toHaveURL(new RegExp(`/runs/${ids.retried}$`));
  await expect(page.getByRole("heading", { name: "durations-retry", level: 1 })).toBeVisible();
});

test("the keyboard reaches a card and opens it", async ({ page }) => {
  await seedSpend();
  await signIn(page, "/decisions");
  await page.locator(".decision").first().focus();
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(/\/runs\//);
});

test("older attempts load a page of runs at a time with the cursor", async ({
  page,
  request,
}, info) => {
  await seedDecisions();
  const bearer = bearerOf(page, urls.api);
  await signIn(page, "/decisions");
  const more = page.getByRole("button", { name: "Load older", exact: true });
  await expect(more).toBeVisible();
  const first = await page.locator(".decision").count();
  await more.scrollIntoViewIfNeeded();
  await shot(page, info, "decisions-paging");
  await more.click();
  await expect(more).toHaveCount(0);
  const listed = await request.get(`${urls.api}/decisions?limit=200`, {
    headers: { Authorization: await bearer },
  });
  const every = ((await listed.json()) as { items: unknown[] }).items.length;
  expect(every).toBeGreaterThan(first);
  await expect(page.locator(".decision")).toHaveCount(every);
});

test("a poll leaves keyboard focus where it was", async ({ page }) => {
  await seedSpend();
  await page.clock.install();
  await signIn(page, "/decisions");
  const second = page.locator(".decision").nth(1);
  await second.focus();
  const key = await second.getAttribute("data-key");
  const focused = (): Promise<string | null> =>
    page.evaluate(() => document.activeElement?.getAttribute("data-key") ?? null);
  const answered = page.waitForResponse((r) => new URL(r.url()).pathname === "/decisions");
  await page.clock.fastForward(16_000);
  await answered;
  await quiesce(page);
  expect(await focused()).toBe(key);
});

test("polling picks up a new attempt without a reload", async ({ page }) => {
  await seedDefault();
  await page.clock.install();
  await signIn(page, "/decisions");
  const before = await page.locator(".decision").count();
  await seedSpend();
  await advanceUntil(page, async () => (await page.locator(".decision").count()) > before);
});

test("with nothing attempted the list says so", async ({ page }, info) => {
  await seedEmpty();
  await signIn(page, "/decisions");
  await expect(page.getByRole("heading", { name: "No attempts yet" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Load older" })).toHaveCount(0);
  await shot(page, info, "decisions-empty");
  await expectAccessible(page);
});

test("a 503 shows the API's sentence and a way to try again", async ({ page }, info) => {
  await injectApi(
    page,
    DECISIONS,
    503,
    {
      error: { code: "store_unavailable", message: "The store did not answer in time; try again." },
    },
    { "Retry-After": "5" },
  );
  await signIn(page, "/decisions");
  await expect(page.getByRole("heading", { name: "The API had an error" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Try again" })).toBeVisible();
  await shot(page, info, "decisions-503");
});

test("a malformed answer is an error notice, not a blank screen", async ({ page }) => {
  await injectApi(page, DECISIONS, 200, { items: [{ run_id: 3 }], next: null });
  await signIn(page, "/decisions");
  await expect(
    page.getByRole("heading", { name: "The API sent something unexpected" }),
  ).toBeVisible();
});

test("touch targets are at least 44 px", { tag: "@layout" }, async ({ page }) => {
  await seedSpend();
  await signIn(page, "/decisions");
  await expect(page.locator(".decision").first()).toBeVisible();
  const targets = page.locator("button, a.decision, nav a");
  const count = await targets.count();
  expect(count).toBeGreaterThan(8);
  for (let i = 0; i < count; i += 1) {
    const box = await targets.nth(i).boundingBox();
    expect(box?.height ?? 0, `target ${i}`).toBeGreaterThanOrEqual(44);
    expect(box?.width ?? 0, `target ${i}`).toBeGreaterThanOrEqual(44);
  }
});
