import { expect, test } from "@playwright/test";
import { scenario } from "../fixtures.ts";
import { seed, shellDelay, standin, urls } from "./backend.ts";
import { expectAccessible, shot, signIn } from "./helpers.ts";

test.beforeEach(async () => {
  await seed(scenario());
});

const UNAVAILABLE = [
  ["Questions", "/questions", "does not list questions"],
  ["Budget", "/budget", "does not report spend"],
  ["Decisions", "/decisions", "does not report routing decisions"],
] as const;

for (const [name, path, reason] of UNAVAILABLE) {
  test(`${name} says plainly that it is not available yet`, async ({ page }, info) => {
    await signIn(page);
    await page.getByRole("navigation", { name: "Primary" }).getByRole("link", { name }).click();
    await expect(page).toHaveURL(new RegExp(`${path}$`));
    await expect(page.getByRole("heading", { name, level: 1 })).toBeVisible();
    await expect(page.getByText(/This screen is not available yet/)).toContainText(reason);
    await expect(page.locator("main button:not(.quiet), main input, main select")).toHaveCount(0);
    await expect(page.locator(".badge")).toHaveCount(0);
    await shot(page, info, name.toLowerCase());
    await expectAccessible(page);
  });
}

test("the tab bar marks the current screen and keeps Runs current on a run", async ({ page }) => {
  await signIn(page);
  const tabs = page.getByRole("navigation", { name: "Primary" });
  await expect(tabs.getByRole("link")).toHaveText(["Runs", "Questions", "Budget", "Decisions"]);
  await expect(tabs.getByRole("link", { name: "Runs" })).toHaveAttribute("aria-current", "page");
  await tabs.getByRole("link", { name: "Budget" }).click();
  await expect(tabs.getByRole("link", { name: "Budget" })).toHaveAttribute("aria-current", "page");
  await expect(tabs.getByRole("link", { name: "Runs" })).not.toHaveAttribute(
    "aria-current",
    "page",
  );
  await page.goBack();
  await expect(tabs.getByRole("link", { name: "Runs" })).toHaveAttribute("aria-current", "page");
});

test("the page is a landmark layout with one h1", async ({ page }) => {
  await signIn(page);
  await expect(page.getByRole("main")).toHaveCount(1);
  await expect(page.getByRole("navigation", { name: "Primary" })).toHaveCount(1);
  await expect(page.getByRole("heading", { level: 1 })).toHaveCount(1);
});

test("nothing on the page loads from another origin except the API and sign-in", async ({
  page,
}) => {
  const origins = new Set<string>();
  page.on("request", (request) => {
    const url = new URL(request.url());
    if (url.protocol.startsWith("http")) origins.add(url.origin);
  });
  await signIn(page);
  await expect(page.locator(".run-card").first()).toBeVisible();
  expect([...origins].sort()).toEqual(
    [urls.dashboard, urls.api, urls.auth].map((u) => new URL(u).origin).sort(),
  );
});

test("the app runs under the proposed Content-Security-Policy with no violations", async ({
  page,
}) => {
  const violations: string[] = [];
  page.on("console", (message) => {
    if (/Content Security Policy|Refused to/i.test(message.text())) violations.push(message.text());
  });
  page.on("pageerror", (error) => violations.push(error.message));
  await signIn(page);
  await page.locator(".run-card", { hasText: "iso-durations" }).first().click();
  await expect(page.getByRole("region", { name: "State" })).toBeVisible();
  await page.waitForFunction(
    async () => (await navigator.serviceWorker.getRegistration()) !== undefined,
  );
  await page.getByRole("link", { name: "Budget" }).click();
  await page.getByRole("button", { name: "Sign out" }).click();
  await expect(page.getByRole("heading", { name: "Sign in to relay" })).toBeVisible();
  expect(violations).toEqual([]);
});

test.describe("dark scheme", () => {
  test.use({ colorScheme: "dark" });

  test("runs and run detail are readable in dark", async ({ page }, info) => {
    await signIn(page);
    await expect(page.locator(".run-card").first()).toBeVisible();
    await shot(page, info, "runs-dark");
    await expectAccessible(page);
    await page.locator(".run-card").first().click();
    await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
    await expect(page.getByRole("region", { name: "State" })).toBeVisible();
    await shot(page, info, "run-detail-dark");
    await expectAccessible(page);
  });
});

test.describe("installability", () => {
  test("the manifest is valid and its icons load", async ({ page, request }) => {
    await page.goto("/");
    const href = await page.locator('link[rel="manifest"]').getAttribute("href");
    expect(href).toBe("/manifest.webmanifest");
    const manifest = (await (await request.get(`${urls.dashboard}${href}`)).json()) as {
      name: string;
      start_url: string;
      display: string;
      icons: { src: string; sizes: string; purpose?: string }[];
    };
    expect(manifest.name).toBe("relay");
    expect(manifest.start_url).toBe("/");
    expect(manifest.display).toBe("standalone");
    const sizes = manifest.icons.map((icon) => icon.sizes);
    expect(sizes).toContain("192x192");
    expect(sizes).toContain("512x512");
    expect(manifest.icons.some((icon) => icon.purpose === "maskable")).toBe(true);
    for (const icon of manifest.icons) {
      const response = await request.get(`${urls.dashboard}${icon.src}`);
      expect(response.ok(), icon.src).toBe(true);
    }
  });

  test("a service worker takes control and caches the shell, never an API response", async ({
    page,
  }) => {
    await signIn(page);
    await page.waitForFunction(
      async () => (await navigator.serviceWorker.getRegistration()) !== undefined,
    );
    await page.reload();
    await page.waitForFunction(() => navigator.serviceWorker.controller !== null);
    await expect(page.locator(".run-card").first()).toBeVisible();
    const cached = await page.evaluate(async () => {
      const urls: string[] = [];
      for (const name of await caches.keys()) {
        for (const request of await (await caches.open(name)).keys()) urls.push(request.url);
      }
      return urls;
    });
    expect(cached.some((url) => url.endsWith("/index.html"))).toBe(true);
    expect(cached.every((url) => new URL(url).origin === urls.dashboard)).toBe(true);
    expect(cached.some((url) => url.endsWith("/config.json"))).toBe(true);
    expect(cached.some((url) => /\/runs|oauth2|\/events/.test(url))).toBe(false);
    const names = await page.evaluate(() => caches.keys());
    expect(names).toHaveLength(1);
    expect(names[0]).toMatch(/^relay-shell-[0-9a-f]{12}$/);
  });

  test("offline, the cached shell starts and says sign-in is unreachable, then recovers", async ({
    page,
    context,
  }) => {
    await signIn(page);
    await page.reload();
    await page.waitForFunction(() => navigator.serviceWorker.controller !== null);
    await expect(page.locator(".run-card").first()).toBeVisible();
    await context.setOffline(true);
    await page.reload();
    await expect(page.getByRole("heading", { name: "Cannot reach sign-in" })).toBeVisible();
    await context.setOffline(false);
    await page.getByRole("button", { name: "Try again" }).click();
    await expect(page.locator(".run-card").first()).toBeVisible();
  });

  test("a slow network falls back to the cached shell after a few seconds", async ({ page }) => {
    test.skip(!standin, "needs the stand-in's delay switch");
    await signIn(page);
    await page.reload();
    await page.waitForFunction(() => navigator.serviceWorker.controller !== null);
    await shellDelay(9000);
    try {
      const started = Date.now();
      await page.reload({ timeout: 8000 });
      expect(Date.now() - started).toBeLessThan(7000);
      await expect(page.getByRole("heading", { name: "Runs", level: 1 })).toBeVisible();
    } finally {
      await shellDelay(0);
    }
  });
});
