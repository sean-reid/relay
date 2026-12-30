import { answeredElsewhere, noticeLink, seedQuestions, type Asked } from "./backend.ts";
import { expect, expectAccessible, shot, signIn, test } from "./helpers.ts";

let ids: Asked;

test.beforeEach(async () => {
  ids = await seedQuestions();
});

test("a notification's link shows the question, changes nothing, then answers it with one tap @layout", async ({
  page,
}, info) => {
  const path = await noticeLink(ids.choices, "api-1-1");
  const credentials: string[] = [];
  page.on("request", (request) => {
    if (request.url().includes("/a/") && request.headers()["authorization"] !== undefined) {
      credentials.push(request.url());
    }
  });

  await page.goto(path);
  await expect(page.getByRole("heading", { name: "Task api", level: 1 })).toBeVisible();
  await expect(page.getByText("The brief says a duration may mix weeks")).toBeVisible();
  const choices = page.getByRole("group", { name: "Choices" }).getByRole("button");
  await expect(choices).toHaveText([
    "Follow the tests",
    "Follow the brief",
    "Accept both forms",
    "Stop this task",
  ]);
  for (const choice of await choices.all()) {
    const box = await choice.boundingBox();
    expect(box?.height ?? 0).toBeGreaterThanOrEqual(44);
  }
  const scroll = await page.evaluate(() => ({
    wide: document.documentElement.scrollWidth,
    shown: document.documentElement.clientWidth,
  }));
  expect(scroll.wide).toBeLessThanOrEqual(scroll.shown);
  await shot(page, info, "answer-link");
  await expectAccessible(page);

  await page.reload();
  await expect(choices).toHaveCount(4);
  await signIn(page, "/questions");
  await expect(page.locator(".badge")).toHaveText("4");

  await page.goto(path);
  await page.getByRole("button", { name: "Follow the brief" }).click();
  await expect(page.getByRole("heading", { name: "Sent", level: 1 })).toBeVisible();
  await expect(page.getByText("Follow the brief", { exact: true })).toBeVisible();
  await shot(page, info, "answer-link-sent");
  await expectAccessible(page);

  await page.goto(path);
  await expect(page.getByRole("heading", { name: "Already answered", level: 1 })).toBeVisible();
  await expect(page.getByRole("link", { name: "Open the dashboard" })).toHaveAttribute(
    "href",
    "/questions",
  );
  await shot(page, info, "answer-link-answered");

  await page.goto(`/runs/${ids.choices}`);
  await expect(page.getByText(/Answered by notification link/)).toBeVisible();
  expect(credentials).toEqual([]);
});

test("an option link opens one confirm button, answers with that option, and shows the answer afterwards @layout", async ({
  page,
}, info) => {
  const path = await noticeLink(ids.choices, "api-1-1", 1);
  const other = await noticeLink(ids.choices, "api-1-1", 2);
  expect(path).not.toBe(other);

  await page.goto(path);
  await expect(page.getByRole("heading", { name: "Task api", level: 1 })).toBeVisible();
  const confirm = page.getByRole("button");
  await expect(confirm).toHaveText('Send "Follow the brief"');
  await expect(confirm).toHaveCount(1);
  expect((await confirm.boundingBox())?.height ?? 0).toBeGreaterThanOrEqual(44);
  await page.reload();
  await expect(confirm).toHaveCount(1);
  await shot(page, info, "answer-link-option");
  await expectAccessible(page);
  await signIn(page, "/questions");
  await expect(page.locator(".badge")).toHaveText("4");

  await page.goto(path);
  await confirm.click();
  await expect(page.getByRole("heading", { name: "Sent", level: 1 })).toBeVisible();
  await expect(page.getByText("Follow the brief", { exact: true })).toBeVisible();

  await page.goto(other);
  await expect(page.getByRole("heading", { name: "Already answered", level: 1 })).toBeVisible();
  await expect(page.getByText("Follow the brief", { exact: true })).toBeVisible();
  await expect(page.getByText("Accept both forms")).toHaveCount(0);
  await shot(page, info, "answer-link-option-answered");
  await expectAccessible(page);

  await page.goto(`/runs/${ids.choices}`);
  await expect(page.getByText(/Answered by notification link/)).toBeVisible();
});

test("an option confirmed after the question was answered shows that answer", async ({ page }) => {
  await page.goto(await noticeLink(ids.choices, "api-1-1", 1));
  const confirm = page.getByRole("button", { name: 'Send "Follow the brief"' });
  await expect(confirm).toBeVisible();
  await answeredElsewhere(ids.choices, "api-1-1", "Keep the tests");
  await confirm.click();
  await expect(page.getByRole("heading", { name: "Already answered", level: 1 })).toBeVisible();
  await expect(page.getByText("Keep the tests", { exact: true })).toBeVisible();
});

test("a link with a changed character opens nothing", async ({ page }, info) => {
  const path = await noticeLink(ids.choices, "api-1-1");
  await page.goto(`${path.slice(0, -2)}${path.endsWith("AA") ? "BB" : "AA"}`);
  await expect(
    page.getByRole("heading", { name: "This link does not open anything", level: 1 }),
  ).toBeVisible();
  await expect(page.getByRole("button", { name: "Follow the tests" })).toHaveCount(0);
  await shot(page, info, "answer-link-refused");
  await signIn(page, "/questions");
  await expect(page.locator(".badge")).toHaveText("4");
});
