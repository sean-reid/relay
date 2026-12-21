import { expect, test } from "@playwright/test";

test("the cart starts empty", async ({ page }) => {
  await page.goto("/");
  await expect(page.locator("#count")).toHaveText("Cart: 0");
});

test("adding an item counts it", async ({ page }) => {
  await page.goto("/");
  await page.click("#add");
  await expect(page.locator("#count")).toHaveText("Cart: 1");
});
