import { noticeLink, seedDefaultQuestion } from "./backend.ts";
import { expect, expectAccessible, shot, signIn, test } from "./helpers.ts";

const TAKEN = /If unanswered, "Follow the tests" is taken at/;

test("the link page and the questions tab say which choice is taken and when @layout", async ({
  page,
}, info) => {
  const { defaulted } = await seedDefaultQuestion();
  const path = await noticeLink(defaulted, "api-1-1");

  await page.goto(path);
  await expect(page.getByRole("heading", { name: "Task api", level: 1 })).toBeVisible();
  await expect(page.getByText(TAKEN)).toBeVisible();
  const scroll = await page.evaluate(() => ({
    wide: document.documentElement.scrollWidth,
    shown: document.documentElement.clientWidth,
  }));
  expect(scroll.wide).toBeLessThanOrEqual(scroll.shown);
  await shot(page, info, "default-link");
  await expectAccessible(page);

  await signIn(page, "/questions");
  await expect(page.getByText(TAKEN)).toBeVisible();
  await shot(page, info, "default-questions");
  await expectAccessible(page);

  await page.goto(`/runs/${defaulted}`);
  await expect(page.getByText(TAKEN)).toBeVisible();
});
