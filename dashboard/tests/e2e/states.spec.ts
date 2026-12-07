import { idpMode, idpReset, seedDefault, startApi, stopApi, urls } from "./backend.ts";
import { bearerOf, expect, injectApi, quiesce, shot, signIn, test } from "./helpers.ts";

const RUNS = `${urls.api}/runs?*`;
let ids: Awaited<ReturnType<typeof seedDefault>>;

test.beforeEach(async () => {
  ids = await seedDefault();
});

test("an unreachable API shows a retryable error, then recovers", async ({ page }, info) => {
  await signIn(page);
  await stopApi();
  await page.reload();
  await expect(page.getByRole("heading", { name: "Cannot reach the API" })).toBeVisible();
  await shot(page, info, "runs-unreachable");
  await startApi();
  await page.getByRole("button", { name: "Try again" }).click();
  await expect(page.locator(".run-card")).toHaveCount(6);
});

test("a token without the read scope gets a 403 and the page says the account is refused", async ({
  page,
}, info) => {
  await idpMode({ access_overrides: { scope: "openid email relay-api/runs:write" } });
  await signIn(page);
  await expect(page.getByRole("heading", { name: "This account cannot read runs" })).toBeVisible();
  await shot(page, info, "runs-forbidden");
});

test("a 401 that survives a token refresh asks the owner to sign in again", async ({ page }) => {
  await idpMode({ access_overrides: { client_id: "someone-else" } });
  await signIn(page);
  await expect(page.getByRole("heading", { name: "Sign in again" })).toBeVisible();
  await idpReset();
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.locator(".run-card")).toHaveCount(6);
});

test("an error after a good load keeps the list and shows a banner", async ({ page }, info) => {
  await page.clock.install();
  await signIn(page);
  await expect(page.locator(".run-card")).toHaveCount(6);
  await stopApi();
  await page.clock.fastForward(16_000);
  await expect(page.getByRole("status").filter({ hasText: "Cannot reach the API." })).toBeVisible();
  await expect(page.locator(".run-card")).toHaveCount(6);
  await shot(page, info, "runs-banner");
});

test("run detail shows the same errors", async ({ page }, info) => {
  await idpMode({ access_overrides: { scope: "openid email relay-api/runs:write" } });
  await signIn(page, `/runs/${ids.publishing}`);
  await expect(page.getByRole("heading", { name: "This account cannot read runs" })).toBeVisible();
  await shot(page, info, "run-forbidden");
  await idpReset();
  await stopApi();
  await page.getByRole("button", { name: "Sign in again" }).click();
  await expect(page.getByRole("heading", { name: "Cannot reach the API" })).toBeVisible();
  await shot(page, info, "run-unreachable");
  await startApi();
});

test("an address that is not a screen shows a not-found page", async ({ page }, info) => {
  await signIn(page, "/nowhere");
  await expect(page.getByRole("heading", { name: "Page not found" })).toBeVisible();
  await shot(page, info, "not-found");
});

test("the old Decisions address shows the not-found page", async ({ page }) => {
  await signIn(page, "/decisions");
  await expect(page.getByRole("heading", { name: "Page not found" })).toBeVisible();
  await expect(page.getByRole("navigation", { name: "Primary" }).getByRole("link")).toHaveCount(3);
});

// The next four answer the page with bodies the real API cannot be made to send on demand.

test("a server error shows the API's sentence", async ({ page }) => {
  await injectApi(page, RUNS, 503, {
    error: { code: "store_unavailable", message: "The store did not answer in time." },
  });
  await signIn(page);
  await expect(page.getByRole("heading", { name: "The API had an error" })).toBeVisible();
  await expect(page.getByText("The store did not answer in time.")).toBeVisible();
});

test("polling honours Retry-After after a 429", async ({ page }) => {
  await page.clock.install();
  let hits = 0;
  await injectApi(
    page,
    RUNS,
    429,
    { error: { code: "throttled", message: "Slow down." } },
    { "Retry-After": "120" },
    () => {
      hits += 1;
    },
  );
  await signIn(page);
  await expect(page.getByRole("heading", { name: "The API asked for a pause" })).toBeVisible();
  expect(hits).toBe(1);
  await page.clock.fastForward(100_000);
  await quiesce(page);
  expect(hits).toBe(1);
  await page.clock.fastForward(30_000);
  await expect.poll(() => hits).toBe(2);
});

test("a run in a state the page does not know lands under needs you", async ({ page, request }) => {
  const token = bearerOf(page, urls.api);
  await signIn(page);
  const listed = await request.get(`${urls.api}/runs?limit=1`, {
    headers: { Authorization: await token },
  });
  const first = ((await listed.json()) as { items: { run: Record<string, unknown> }[] }).items[0];
  const base = first?.run ?? {};
  await injectApi(page, RUNS, 200, {
    items: [
      {
        run: { ...base, run_id: "88888888-aaaa-4aaa-8aaa-000000000008", state: "weird_state" },
        summary: null,
      },
    ],
    next: null,
  });
  await page.reload();
  const needs = page.locator("section", { has: page.getByRole("heading", { name: "Needs you" }) });
  await expect(needs.locator(".run-card")).toHaveCount(1);
  await expect(needs).toContainText("weird state");
});

test("a malformed body shows an error notice instead of a blank screen", async ({ page }, info) => {
  await injectApi(page, RUNS, 200, { items: "nope", next: null });
  await signIn(page);
  await expect(
    page.getByRole("heading", { name: "The API sent something unexpected" }),
  ).toBeVisible();
  await expect(page.getByRole("navigation", { name: "Primary" })).toBeVisible();
  await shot(page, info, "runs-malformed");
});
