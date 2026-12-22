import { expect, test } from "@playwright/test";

test("the cart counts two items after one click", async ({ page }) => {
  await page.goto("/");
  await page.click("#add");
  await expect(page.locator("#count")).toHaveText("Cart: 2", { timeout: 2000 });
});
