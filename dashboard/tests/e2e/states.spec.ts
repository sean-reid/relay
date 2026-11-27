import { expect, test } from "@playwright/test";
import { IDS, scenario } from "../fixtures.ts";
import { seed, urls } from "./backend.ts";
import { expectAccessible, mockApi, quiesce, shot, signIn } from "./helpers.ts";

const RUNS = `${urls.api}/runs?*`;

test.beforeEach(async () => {
  await seed(scenario());
});

test("an empty list says there are no runs yet", async ({ page }, info) => {
  await mockApi(page, RUNS, 200, { items: [], next: null });
  await signIn(page);
  await expect(page.getByRole("heading", { name: "No runs yet" })).toBeVisible();
  await expect(page.locator(".run-card")).toHaveCount(0);
  await shot(page, info, "runs-empty");
  await expectAccessible(page);
});

test("an unreachable API shows a retryable error, then recovers", async ({ page }, info) => {
  await signIn(page);
  await page.route(RUNS, (route) => route.abort("failed"));
  await page.reload();
  await expect(page.getByRole("heading", { name: "Cannot reach the API" })).toBeVisible();
  await shot(page, info, "runs-unreachable");
  await page.unroute(RUNS);
  await page.getByRole("button", { name: "Try again" }).click();
  await expect(page.locator(".run-card")).toHaveCount(6);
});

test("a 403 says the account is refused", async ({ page }, info) => {
  await mockApi(page, RUNS, 403, { message: "Forbidden" });
  await signIn(page);
  await expect(page.getByRole("heading", { name: "This account cannot read runs" })).toBeVisible();
  await shot(page, info, "runs-forbidden");
});

test("a 401 that survives a token refresh asks the owner to sign in again", async ({ page }) => {
  await mockApi(page, RUNS, 401, { message: "Unauthorized" });
  await signIn(page);
  await expect(page.getByRole("heading", { name: "Sign in again" })).toBeVisible();
  await page.unroute(RUNS);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.locator(".run-card")).toHaveCount(6);
});

test("a server error shows the API's sentence", async ({ page }) => {
  await mockApi(page, RUNS, 503, {
    error: { code: "store_unavailable", message: "The store did not answer in time." },
  });
  await signIn(page);
  await expect(page.getByRole("heading", { name: "The API had an error" })).toBeVisible();
  await expect(page.getByText("The store did not answer in time.")).toBeVisible();
});

test("an error after a good load keeps the list and shows a banner", async ({ page }, info) => {
  await page.clock.install();
  await signIn(page);
  await expect(page.locator(".run-card")).toHaveCount(6);
  await page.route(RUNS, (route) => route.abort("failed"));
  await page.clock.fastForward(16_000);
  await expect(page.getByRole("status").filter({ hasText: "Cannot reach the API." })).toBeVisible();
  await expect(page.locator(".run-card")).toHaveCount(6);
  await shot(page, info, "runs-banner");
});

test("polling honours Retry-After after a 429", async ({ page }) => {
  await page.clock.install();
  let hits = 0;
  await mockApi(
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

test("run detail shows the same errors", async ({ page }, info) => {
  await mockApi(page, `${urls.api}/runs/${IDS.publishing}`, 403, { message: "Forbidden" });
  await signIn(page, `/runs/${IDS.publishing}`);
  await expect(page.getByRole("heading", { name: "This account cannot read runs" })).toBeVisible();
  await shot(page, info, "run-forbidden");
  await page.unroute(`${urls.api}/runs/${IDS.publishing}`);
  await page.route(`${urls.api}/runs/${IDS.publishing}`, (route) => route.abort("failed"));
  await page.reload();
  await expect(page.getByRole("heading", { name: "Cannot reach the API" })).toBeVisible();
  await shot(page, info, "run-unreachable");
});

test("an address that is not a screen shows a not-found page", async ({ page }, info) => {
  await signIn(page, "/nowhere");
  await expect(page.getByRole("heading", { name: "Page not found" })).toBeVisible();
  await shot(page, info, "not-found");
});

test("a run in a state the page does not know lands under needs you", async ({ page }) => {
  const base = scenario()[2]?.run ?? {};
  await mockApi(page, RUNS, 200, {
    items: [{ ...base, run_id: "88888888-aaaa-4aaa-8aaa-000000000008", state: "weird_state" }],
    next: null,
  });
  await signIn(page);
  const needs = page.locator("section", { has: page.getByRole("heading", { name: "Needs you" }) });
  await expect(needs.locator(".run-card")).toHaveCount(1);
  await expect(needs).toContainText("weird state");
});

test("a malformed body shows an error notice instead of a blank screen", async ({ page }, info) => {
  await mockApi(page, RUNS, 200, { items: "nope", next: null });
  await signIn(page);
  await expect(
    page.getByRole("heading", { name: "The API sent something unexpected" }),
  ).toBeVisible();
  await expect(page.getByRole("navigation", { name: "Primary" })).toBeVisible();
  await shot(page, info, "runs-malformed");
});
