import {
  holdMonth,
  monthLimit,
  seedDefault,
  seedEmpty,
  seedSpend,
  seedUnusable,
  urls,
} from "./backend.ts";
import {
  advanceUntil,
  expect,
  expectAccessible,
  injectApi,
  shot,
  signIn,
  test,
} from "./helpers.ts";

const BUDGET = `${urls.api}/budget*`;

async function inBothSchemes(
  page: Parameters<typeof shot>[0],
  info: Parameters<typeof shot>[1],
  name: string,
): Promise<void> {
  for (const scheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await shot(page, info, `${name}-${scheme}`);
    await expectAccessible(page);
  }
  await page.emulateMedia({ colorScheme: "light" });
}

test("the month's spend is the headline with a meter against the limit", async ({ page }, info) => {
  await seedSpend();
  await signIn(page, "/budget");
  const hero = page.getByRole("region", { name: "Spent or held this month" });
  await expect(hero).toContainText("$0.71");
  await expect(hero).toContainText("14.2% of $5.00 limit");
  await expect(hero).toContainText("$4.29 left");
  const meter = hero.getByRole("meter", { name: "Spent against the monthly limit" });
  await expect(meter).toHaveAttribute("aria-valuetext", "14.2% of $5.00 limit");
  await expect(page.getByRole("heading", { name: "Budget", level: 1 })).toBeVisible();
  await expect(
    page.getByRole("navigation", { name: "Primary" }).getByRole("link", { name: "Budget" }),
  ).toHaveAttribute("aria-current", "page");
  await inBothSchemes(page, info, "budget");
});

test("settled and held are two tiles, with runs and the cost per accepted attempt", async ({
  page,
}) => {
  await seedSpend();
  await signIn(page, "/budget");
  await expect(page.locator('[data-tile="settled"]')).toContainText("$0.21");
  await expect(page.locator('[data-tile="held"]')).toContainText("$0.50");
  await expect(page.locator('[data-tile="runs"]')).toContainText("4");
  await expect(page.locator('[data-tile="accepted"]')).toContainText("$0.04");
});

test("each model has a meter with a text figure beside it", async ({ page }) => {
  await seedSpend();
  await signIn(page, "/budget");
  const sonnet = page.locator('[data-model="sonnet"]');
  await expect(sonnet).toContainText("$0.70");
  await expect(sonnet).toContainText("98.2% of the month");
  await expect(sonnet.getByRole("meter", { name: "sonnet share of spend" })).toBeVisible();
  const haiku = page.locator('[data-model="haiku"]');
  await expect(haiku).toContainText("$0.01");
  await expect(haiku).toContainText("1.7% of the month");
  const order = await page
    .locator("[data-model]")
    .evaluateAll((nodes) => nodes.map((node) => node.getAttribute("data-model")));
  expect(order).toEqual(["sonnet", "haiku"]);
});

test("the per-run table lists each run by spend and links to it", async ({ page }) => {
  const ids = await seedSpend();
  await signIn(page, "/budget");
  const rows = page.locator("table.table tbody tr");
  await expect(rows).toHaveCount(4);
  await expect(rows.nth(2)).toContainText("durations-retry");
  await expect(rows.nth(2)).toContainText("$0.05");
  await expect(rows.nth(3)).toContainText("store-seam");
  await expect(rows.nth(3)).toContainText("$0.50");
  await expect(rows.nth(3)).toContainText("$0.50 held");
  await rows.nth(2).getByRole("link").click();
  await expect(page).toHaveURL(new RegExp(`/runs/${ids.retried}$`));
});

test("the previous month holds only what that month spent", async ({ page }) => {
  await seedSpend();
  await signIn(page, "/budget");
  const next = page.getByRole("button", { name: "Next month" });
  await expect(next).toBeDisabled();
  await page.getByRole("button", { name: "Previous month" }).click();
  await expect(next).toBeEnabled();
  const hero = page.getByRole("region", { name: "Spent or held this month" });
  await expect(hero).toContainText("$3.00");
  await expect(hero).toContainText("60% of $5.00 limit");
  await expect(page.locator('[data-tile="runs"]')).toContainText("1");
  await expect(page.locator("table.table tbody tr")).toHaveCount(1);
  await next.click();
  await expect(hero).toContainText("$0.71");
  await expect(next).toBeDisabled();
});

test("with no limit set the figure is plain and there is no meter", async ({ page }, info) => {
  await seedSpend();
  await monthLimit(null);
  await signIn(page, "/budget");
  const hero = page.getByRole("region", { name: "Spent or held this month" });
  await expect(hero).toContainText("$0.71");
  await expect(hero).toContainText("No monthly limit is set.");
  await expect(hero.getByRole("meter")).toHaveCount(0);
  await expect(hero).not.toContainText("left");
  await shot(page, info, "budget-no-limit");
  await expectAccessible(page);
});

test("a limit that is spent shows how far over", async ({ page }) => {
  await seedSpend();
  await monthLimit("0.50");
  await signIn(page, "/budget");
  const hero = page.getByRole("region", { name: "Spent or held this month" });
  await expect(hero).toContainText("142.3% of $0.50 limit");
  await expect(hero).toContainText("$0.21 over");
  await expect(hero.getByRole("meter")).toHaveAttribute("aria-valuenow", "100");
});

test("a month that is spent or held names the command that raises the limit", async ({
  page,
}, info) => {
  await seedSpend();
  await monthLimit("5.00");
  await signIn(page, "/budget");
  const raise = page.locator("[data-raise]");
  await expect(page.locator('[data-tile="settled"]')).toContainText("$0.21");
  await expect(raise).toHaveCount(0);
  await monthLimit("0.50");
  await page.reload();
  await expect(raise).toHaveText(
    "To raise the limit, run uv run relay-cloud limit --month-usd AMOUNT",
  );
  await expect(page.getByRole("region", { name: "Spent or held this month" })).toContainText(
    "over",
  );
  await inBothSchemes(page, info, "budget-raise");
  await page.getByRole("button", { name: "Previous month" }).click();
  await expect(raise).toHaveCount(0);
  await monthLimit("5.00");
  await holdMonth();
  await page.reload();
  await expect(raise).toBeVisible();
  await expect(raise).toContainText("relay-cloud limit --month-usd");
});

test("evidence that could not be read is said in a line above the figures", async ({
  page,
}, info) => {
  await seedUnusable();
  await signIn(page, "/budget");
  await expect(page.locator("[data-unusable]")).toContainText(
    "1 evidence record could not be read and is left out, so these figures may be low.",
  );
  await expect(page.getByRole("region", { name: "Spent or held this month" })).toContainText(
    "$0.71",
  );
  await shot(page, info, "budget-unusable");
});

test("a month with nothing recorded says so", async ({ page }, info) => {
  await seedEmpty();
  await signIn(page, "/budget");
  await expect(page.locator("[data-empty]")).toContainText("No attempts were recorded in");
  await expect(page.locator('[data-tile="settled"]')).toContainText("$0.00");
  await expect(page.locator('[data-tile="accepted"]')).toContainText("None yet");
  await expect(page.getByRole("heading", { name: "By model" })).toHaveCount(0);
  await shot(page, info, "budget-empty");
  await expectAccessible(page);
});

test("a 503 shows the API's sentence and a way to try again", async ({ page }, info) => {
  await injectApi(
    page,
    BUDGET,
    503,
    {
      error: { code: "store_unavailable", message: "The store did not answer in time; try again." },
    },
    { "Retry-After": "5" },
  );
  await signIn(page, "/budget");
  await expect(page.getByRole("heading", { name: "The API had an error" })).toBeVisible();
  await expect(page.getByText("The store did not answer in time; try again.")).toBeVisible();
  await expect(page.getByRole("button", { name: "Try again" })).toBeVisible();
  await shot(page, info, "budget-503");
  await expectAccessible(page);
});

test("a malformed answer is an error notice, not a blank screen", async ({ page }) => {
  await injectApi(page, BUDGET, 200, { month: "2026-11" });
  await signIn(page, "/budget");
  await expect(
    page.getByRole("heading", { name: "The API sent something unexpected" }),
  ).toBeVisible();
});

test("the figures follow a new attempt on the next poll without a reload", async ({ page }) => {
  await seedDefault();
  await page.clock.install();
  await signIn(page, "/budget");
  const hero = page.getByRole("region", { name: "Spent or held this month" });
  await expect(hero).toContainText("$0.16");
  await seedSpend();
  await advanceUntil(page, async () => (await hero.textContent())?.includes("$0.71") ?? false);
});

test("touch targets on the screen are at least 44 px and the keyboard reaches the run links @layout", async ({
  page,
}) => {
  await seedSpend();
  await signIn(page, "/budget");
  await expect(page.locator("table.table tbody tr")).toHaveCount(4);
  const targets = page.locator("button, a.cell-link, nav a");
  const count = await targets.count();
  expect(count).toBeGreaterThan(8);
  for (let i = 0; i < count; i += 1) {
    const box = await targets.nth(i).boundingBox();
    expect(box?.height ?? 0, `target ${i}`).toBeGreaterThanOrEqual(44);
    expect(box?.width ?? 0, `target ${i}`).toBeGreaterThanOrEqual(44);
  }
  await page.locator("a.cell-link").first().focus();
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(/\/runs\//);
});

test("coming back to the budget shows the last figures while the refresh is in flight", async ({
  page,
}, info) => {
  await seedSpend();
  await signIn(page, "/budget");
  const hero = page.getByRole("region", { name: "Spent or held this month" });
  await expect(hero).toContainText("$0.71");
  const nav = page.getByRole("navigation", { name: "Primary" });
  await nav.getByRole("link", { name: "Runs" }).click();
  await expect(page.locator(".run-card").first()).toBeVisible();
  let release: () => void = () => undefined;
  const held = new Promise<void>((resolve) => {
    release = resolve;
  });
  await page.route(BUDGET, async (route) => {
    await held;
    await route.continue();
  });
  await nav.getByRole("link", { name: "Budget" }).click();
  await expect(hero).toContainText("$0.71");
  await expect(page.getByText("Loading the budget")).toHaveCount(0);
  await shot(page, info, "budget-back-while-refreshing");
  release();
  await expect(hero).toContainText("$0.71");
});

test("a reload draws the last figures before the API answers", async ({ page }, info) => {
  await seedSpend();
  await signIn(page, "/budget");
  const hero = page.getByRole("region", { name: "Spent or held this month" });
  await expect(hero).toContainText("$0.71");
  let release: () => void = () => undefined;
  const held = new Promise<void>((resolve) => {
    release = resolve;
  });
  await page.route(BUDGET, async (route) => {
    await held;
    await route.continue();
  });
  await page.reload();
  await expect(hero).toContainText("$0.71");
  await expect(page.getByText("Loading the budget")).toHaveCount(0);
  await shot(page, info, "budget-reload-while-refreshing");
  release();
  await expect(hero).toContainText("$0.71");
});
