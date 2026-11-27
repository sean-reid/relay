import AxeBuilder from "@axe-core/playwright";
import { expect, test as base, type Page, type TestInfo } from "@playwright/test";
import { idpReset, startApi } from "./backend.ts";

// Every test starts with the identity provider at its defaults and the API running.
export const test = base.extend<{ stack: undefined }>({
  stack: [
    async ({ page: _page }, use) => {
      await idpReset();
      await startApi();
      await use(undefined);
      await startApi();
    },
    { auto: true },
  ],
});

export { expect };

export async function signIn(page: Page, path = "/"): Promise<void> {
  await page.goto(path);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("navigation", { name: "Primary" })).toBeVisible();
}

export async function shot(page: Page, info: TestInfo, name: string): Promise<void> {
  await page.screenshot({
    path: `screenshots/${info.project.name}/${name}.png`,
    fullPage: false,
  });
}

export async function expectAccessible(page: Page): Promise<void> {
  const result = await new AxeBuilder({ page })
    .withTags(["wcag2a", "wcag2aa", "wcag21aa"])
    .analyze();
  expect(
    result.violations.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`),
  ).toEqual([]);
}

const CORS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Headers": "authorization, content-type",
  "Access-Control-Expose-Headers": "retry-after",
};

/** Answers matching API requests with a body the real API cannot be made to send on demand. */
export async function injectApi(
  page: Page,
  pattern: string,
  status: number,
  body: unknown,
  headers: Record<string, string> = {},
  onRequest: () => void = () => undefined,
): Promise<void> {
  await page.route(pattern, async (route) => {
    if (route.request().method() === "OPTIONS") {
      await route.fulfill({ status: 204, headers: CORS });
      return;
    }
    onRequest();
    await route.fulfill({
      status,
      contentType: "application/json",
      headers: { ...CORS, ...headers },
      body: JSON.stringify(body),
    });
  });
}

/** Resolves once a request issued now has finished, so any request issued before it has been seen. */
export async function quiesce(page: Page): Promise<void> {
  for (let i = 0; i < 2; i += 1) {
    const sentinel = page.waitForRequest((r) => r.url().includes(`/config.json?sentinel=${i}`));
    await page.evaluate((n) => fetch(`/config.json?sentinel=${n}`).then(() => undefined), i);
    await sentinel;
  }
}

/** The bearer token the page sends to the API, read off its first request. */
export async function bearerOf(page: Page, apiUrl: string): Promise<string> {
  const request = await page.waitForRequest(
    (r) => r.url().startsWith(apiUrl) && r.method() === "GET" && "authorization" in r.headers(),
  );
  return request.headers()["authorization"] ?? "";
}
