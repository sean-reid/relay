import type { Locator, Page, Request } from "@playwright/test";
import { urls } from "./backend.ts";
import { expect } from "./helpers.ts";

export const state = (page: Page): Locator => page.getByRole("region", { name: "State" });

export const control = (page: Page, name: string): Locator =>
  state(page).getByRole("button", { name, exact: true });

export const status = (page: Page): Locator => page.locator("[data-key='control-status']");
export const live = (page: Page): Locator => page.locator(".sr-only[role='status']");
export const confirmGroup = (page: Page): Locator =>
  page.getByRole("group", {
    name: "Cancel this run? Accepted work stays on its branch. No pull request is opened.",
  });
export const hold = (page: Page): Locator => page.locator("[data-key='hold']");

export const HELD =
  /^Everything was paused (just now|\d+ (s|min|h) ago)\. No run starts new work until you resume\.$/;
/** The month banner as it reads now, for a hold set by the harness a moment ago. */
export function monthHeld(): string {
  const month = new Date().toLocaleString("en-US", {
    month: "long",
    year: "numeric",
    timeZone: "UTC",
  });
  return `The model spending limit for ${month} is reached. No run starts new work until next month, or until the loop is started again with a larger limit. Finished work is still published.`;
}
export const DAMAGED =
  "This run's last request cannot be read. The controller holds the run until it can.";

/** Every POST to a path ending in `suffix`, as the page sends them. */
export function posts(page: Page, suffix: string): Request[] {
  const seen: Request[] = [];
  page.on("request", (request) => {
    if (request.method() === "POST" && request.url().endsWith(suffix)) seen.push(request);
  });
  return seen;
}

export async function tabTo(page: Page, key: string): Promise<void> {
  for (let presses = 0; presses < 60; presses += 1) {
    const at = await page.evaluate(() => document.activeElement?.getAttribute("data-key") ?? "");
    if (at === key) return;
    await page.keyboard.press("Tab");
  }
  throw new Error(`Tab never reached ${key}`);
}

/** Every button inside `scope` is at least 44px tall. */
export async function expectTouchable(scope: Locator): Promise<void> {
  const buttons = await scope.getByRole("button").all();
  expect(buttons.length).toBeGreaterThan(0);
  for (const button of buttons) {
    await expect
      .poll(async () => (await button.boundingBox())?.height ?? 0)
      .toBeGreaterThanOrEqual(44);
  }
}

/** Every button is one line: its text fits the height of a single line plus its padding. */
export async function expectOneLine(scope: Locator): Promise<void> {
  for (const button of await scope.getByRole("button").all()) {
    const lines = await button.evaluate((el) => {
      const range = document.createRange();
      range.selectNodeContents(el);
      return new Set([...range.getClientRects()].map((rect) => Math.round(rect.top))).size;
    });
    expect(lines).toBe(1);
  }
}

/** The page is no wider than the screen, so nothing runs off the side. */
export async function expectNoSideScroll(page: Page): Promise<void> {
  const overflow = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  );
  expect(overflow).toBeLessThanOrEqual(0);
}

/** Rewrites the body of the run's detail read, so the page gets what the API will not send. */
export async function rewriteRun(
  page: Page,
  id: string,
  change: (body: Record<string, unknown>) => Record<string, unknown>,
): Promise<void> {
  await page.route(`${urls.api}/runs/${id}`, async (route) => {
    if (route.request().method() !== "GET") {
      await route.continue();
      return;
    }
    const real = await route.fetch();
    const body = (await real.json()) as Record<string, unknown>;
    await route.fulfill({
      response: real,
      headers: { ...real.headers(), "Access-Control-Allow-Origin": "*" },
      json: change(body),
    });
  });
}

/** Answers GET /control with a 500 while `failing()` is true, and counts those answers. */
export async function failStoreReads(page: Page, failing: () => boolean): Promise<() => number> {
  let failed = 0;
  const cors = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Headers": "authorization, content-type",
  };
  await page.route(`${urls.api}/control`, async (route) => {
    const method = route.request().method();
    if (method === "OPTIONS") {
      await route.fulfill({ status: 204, headers: cors });
    } else if (method === "GET" && failing()) {
      failed += 1;
      await route.fulfill({
        status: 500,
        headers: cors,
        json: { error: { code: "store_unavailable", message: "The store did not answer." } },
      });
    } else {
      await route.continue();
    }
  });
  return () => failed;
}

/** Asks the API for something as the owner, so the page's copy of it goes stale. */
export async function asOwner(page: Page, bearer: string, path: string): Promise<number> {
  const response = await page.request.post(`${urls.api}${path}`, {
    headers: { Authorization: bearer },
  });
  return response.status();
}
