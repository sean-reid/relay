import AxeBuilder from "@axe-core/playwright";
import type { Locator, Page, Request, TestInfo } from "@playwright/test";
import { urls } from "./backend.ts";
import { expect, expectAccessible, shot } from "./helpers.ts";

export const SENT = "Answer recorded. The run continues when the controller next works it.";
export const DROPPED = "Answer recorded. The task will be failed when the run is next worked.";
export const BROKEN = "The store did not answer in time; try again.";

export const tabs = (page: Page) => page.getByRole("navigation", { name: "Primary" });
export const cards = (page: Page) => page.locator("article.question");
export const cardOf = (page: Page, project: string) => cards(page).filter({ hasText: project });
export const field = (card: Locator) => card.getByLabel("Your answer");
export const send = (card: Locator) => card.getByRole("button", { name: "Send", exact: true });
/** The Send button whatever it reads: it says "Sending" while an answer is in flight. */
export const sendButton = (card: Locator) => card.locator("[data-key^='send:']");
export const sentBlock = (card: Locator) => card.locator("[data-key^='sent:']");
export const live = (page: Page) => page.locator("[aria-live='polite']");
/** The API's question list, not the dashboard page that shares its path. */
export const listUrl = (url: URL): boolean =>
  url.origin === new URL(urls.api).origin && url.pathname === "/questions";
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
    await accessible(page);
  }
  await page.emulateMedia({ colorScheme: "light" });
}

/** The suite's axe pass, and the heading-order rule, which the WCAG tags leave out. */
export async function accessible(page: Page): Promise<void> {
  await expectAccessible(page);
  const result = await new AxeBuilder({ page }).withRules(["heading-order"]).analyze();
  expect(
    result.violations.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`),
  ).toEqual([]);
}

/** Waits for the box to be at least 44 px tall; a box read once can be read mid-layout. */
export async function tall(target: Locator): Promise<void> {
  await expect
    .poll(async () => (await target.boundingBox())?.height ?? 0, { intervals: [50, 100, 250] })
    .toBeGreaterThanOrEqual(44);
}

/** The levels of the page's headings, in order. */
export function headingLevels(page: Page): Promise<number[]> {
  return page.evaluate(() =>
    [...document.querySelectorAll("h1, h2, h3, h4, h5, h6")].map((el) => Number(el.tagName[1])),
  );
}

export function noSkippedLevel(levels: number[]): boolean {
  return levels.every((level, index) => index === 0 || level <= (levels[index - 1] ?? 0) + 1);
}

export interface Held {
  /** How many answers have reached the network. */
  sent: () => number;
  release: () => void;
}

/** Holds every answer POST at the network until `release`, so the card stays sending. */
export async function holdAnswers(page: Page): Promise<Held> {
  let release: () => void = () => undefined;
  const gate = new Promise<void>((resolve) => {
    release = resolve;
  });
  let count = 0;
  await page.route(answerUrl, async (route) => {
    if (route.request().method() !== "POST") {
      await route.continue();
      return;
    }
    count += 1;
    await gate;
    await route.continue();
  });
  return { sent: () => count, release };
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
