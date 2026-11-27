import AxeBuilder from "@axe-core/playwright";
import { expect, type Page, type TestInfo } from "@playwright/test";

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

export async function mockApi(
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
