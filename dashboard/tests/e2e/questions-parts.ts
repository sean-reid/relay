import type { Locator, Page, Request, TestInfo } from "@playwright/test";
import { expect, expectAccessible, shot } from "./helpers.ts";

export const SENT = "Answer recorded. The run continues when the controller next works it.";
export const DROPPED = "Answer recorded. The task will be failed when the run is next worked.";
export const BROKEN = "The store did not answer in time; try again.";

export const tabs = (page: Page) => page.getByRole("navigation", { name: "Primary" });
export const cards = (page: Page) => page.locator("article.question");
export const cardOf = (page: Page, project: string) => cards(page).filter({ hasText: project });
export const field = (card: Locator) => card.getByLabel("Your answer");
export const send = (card: Locator) => card.getByRole("button", { name: "Send", exact: true });
export const sentBlock = (card: Locator) => card.locator("[data-key^='sent:']");
export const live = (page: Page) => page.locator("[aria-live='polite']");
export const answerUrl = "**/runs/*/questions/*/answer";

export function posts(page: Page): Request[] {
  const seen: Request[] = [];
  page.on("request", (request) => {
    if (request.method() === "POST" && request.url().endsWith("/answer")) seen.push(request);
  });
  return seen;
}

export async function tabTo(page: Page, key: string): Promise<void> {
  for (let presses = 0; presses < 80; presses += 1) {
    const at = await page.evaluate(() => document.activeElement?.getAttribute("data-key") ?? "");
    if (at === key) return;
    await page.keyboard.press("Tab");
  }
  throw new Error(`Tab never reached ${key}`);
}

/** A screenshot and an axe pass in light, then the same in dark; 768 keeps the axe passes only. */
export async function inBoth(page: Page, info: TestInfo, name: string): Promise<void> {
  for (const scheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    if (info.project.name !== "w768") await shot(page, info, `${name}-${scheme}`);
    await expectAccessible(page);
  }
  await page.emulateMedia({ colorScheme: "light" });
}

export async function notBody(page: Page): Promise<void> {
  await expect
    .poll(() => page.evaluate(() => document.activeElement === document.body))
    .toBe(false);
}

export async function overflow(
  page: Page,
  selector: string,
): Promise<{ page: number; box: number }> {
  return page.evaluate((query) => {
    const el = document.querySelector<HTMLElement>(query);
    return {
      page: document.documentElement.scrollWidth - document.documentElement.clientWidth,
      box: el ? el.scrollWidth - el.clientWidth : -1,
    };
  }, selector);
}
