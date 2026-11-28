import { runWorked, seedEmpty, seedManyQuestions, seedQuestions, type Asked } from "./backend.ts";
import { advanceUntil, expect, quiesce, signIn, test } from "./helpers.ts";
import {
  SENT,
  DROPPED,
  tabs,
  cards,
  cardOf,
  field,
  send,
  sentBlock,
  live,
  posts,
  inBoth,
  overflow,
} from "./questions-parts.ts";

let ids: Asked;

test.beforeEach(async () => {
  ids = await seedQuestions();
});

test("the tab lists waiting questions oldest first and the tab bar counts them", async ({
  page,
}, info) => {
  await signIn(page);
  await expect(page.locator(".badge")).toHaveText("4");
  await tabs(page).getByRole("link", { name: "Questions, 4 waiting" }).click();
  await expect(page).toHaveURL(/\/questions$/);
  await expect(page.getByRole("heading", { name: "Questions", level: 1 })).toBeVisible();
  await expect(tabs(page).getByRole("link", { name: /^Questions/ })).toHaveAttribute(
    "aria-current",
    "page",
  );
  await expect(cards(page)).toHaveCount(4);
  await expect(cards(page)).toContainText([
    /durations-weeks/,
    /iso-durations/,
    /durations-parse/,
    /config-loader/,
  ]);
  await expect(page.getByText("4 questions waiting")).toBeVisible();
  await expect(page.locator(".badge")).toHaveText("4");

  const first = cardOf(page, "durations-weeks");
  await expect(first.getByRole("heading", { name: "api", level: 3 })).toBeVisible();
  await expect(first).toContainText("Conflicting instructions");
  await expect(first).toContainText(
    "The brief says a duration may mix weeks with other units, but two protected tests reject P1W2D. Which should hold?",
  );
  await expect(first).toContainText(/asked \d+ min ago/);
  await expect(first.getByRole("link", { name: ids.choices.slice(0, 8) })).toHaveAttribute(
    "href",
    `/runs/${ids.choices}`,
  );
  await expect(cardOf(page, "durations-parse")).toContainText("Task is stuck");
  for (const name of ["Follow the tests", "Follow the brief", "Cancel this task"]) {
    const box = await first.getByRole("button", { name }).boundingBox();
    expect(box?.height ?? 0, name).toBeGreaterThanOrEqual(44);
  }
  await expect(send(first)).toBeDisabled();
  expect((await overflow(page, "article.question")).page).toBeLessThanOrEqual(0);
  await inBoth(page, info, "questions-1-list");
});

test("the badge reads 9+ when ten questions wait, on every screen", async ({ page }) => {
  await seedManyQuestions();
  await signIn(page);
  await expect(page.locator(".badge")).toHaveText("9+");
  await expect(
    tabs(page).getByRole("link", { name: "Questions, more than nine waiting" }),
  ).toBeVisible();
  await tabs(page)
    .getByRole("link", { name: /^Questions/ })
    .click();
  await expect(cards(page)).toHaveCount(10);
  await expect(page.locator(".badge")).toHaveText("9+");
  await tabs(page).getByRole("link", { name: "Budget" }).click();
  await expect(page.locator(".badge")).toHaveText("9+");
});

test("a choice fills the text and focuses Send without sending; Send records the answer", async ({
  page,
}, info) => {
  await page.clock.install();
  const sent = posts(page);
  await signIn(page, "/questions");
  const card = cardOf(page, "durations-weeks");
  await card.getByRole("button", { name: "Follow the brief" }).click();
  await expect(field(card)).toHaveValue("Follow the brief");
  await expect(send(card)).toBeEnabled();
  await expect(send(card)).toBeFocused();
  await quiesce(page);
  expect(sent).toHaveLength(0);
  await inBoth(page, info, "questions-2-chosen");

  await send(card).click();
  await expect(sentBlock(card)).toContainText(SENT);
  await expect(sentBlock(card)).toBeFocused();
  await expect(live(page)).toHaveText(SENT);
  await expect(page.locator(".badge")).toHaveText("3");
  await expect(page.getByText("3 questions waiting")).toBeVisible();
  expect(sent).toHaveLength(1);
  expect(JSON.parse(sent[0]?.postData() ?? "{}")).toEqual({
    answer: "Follow the brief",
    expected_version: 0,
  });
  expect(((await (await sent[0]?.response())?.json()) as { drops: boolean }).drops).toBe(false);
  await inBoth(page, info, "questions-3-sent");

  await advanceUntil(page, async () => (await cards(page).count()) === 3);
  await expect(card).toHaveCount(0);
  await expect(cards(page).first()).toBeFocused();
  await expect(live(page)).toHaveText(SENT);
});

test("the run stays waiting until the controller works it, and then goes on", async ({ page }) => {
  await signIn(page, "/questions");
  const card = cardOf(page, "durations-weeks");
  await card.getByRole("button", { name: "Follow the brief" }).click();
  await send(card).click();
  await expect(sentBlock(card)).toBeVisible();

  await page.goto(`/runs/${ids.choices}`);
  await expect(page.getByRole("region", { name: "State" })).toContainText("question");
  await expect(page.locator(".asks")).toContainText("Answered by");
  expect(await runWorked(ids.choices)).toBe("publishing");
  await page.reload();
  await expect(page.getByRole("region", { name: "State" })).toContainText("ready to publish");
  await expect(page.locator(".asks .given .q-text")).toHaveText("Follow the brief");
});

test("free text answers a question that has no choices", async ({ page }) => {
  const sent = posts(page);
  await signIn(page, "/questions");
  const card = cardOf(page, "iso-durations");
  await expect(card.getByRole("group", { name: "Choices" })).toHaveCount(0);
  await expect(send(card)).toBeDisabled();
  await field(card).fill("Yes, accept lower-case unit letters.");
  await expect(send(card)).toBeEnabled();
  await send(card).click();
  await expect(sentBlock(card)).toContainText(SENT);
  await expect(sentBlock(card)).toContainText("Yes, accept lower-case unit letters.");
  expect(JSON.parse(sent[0]?.postData() ?? "{}")).toEqual({
    answer: "Yes, accept lower-case unit letters.",
    expected_version: 0,
  });
});

test("Send needs 1 to 2000 characters and the count shows near the limit", async ({ page }) => {
  await signIn(page, "/questions");
  const card = cardOf(page, "iso-durations");
  const text = field(card);
  await text.fill("   \n ");
  await expect(send(card)).toBeDisabled();
  await text.fill("x".repeat(1799));
  await expect(card.getByText(/of 2,000/)).toHaveCount(0);
  await text.fill("x".repeat(1800));
  await expect(card.getByText("1,800 of 2,000")).toBeVisible();
  await text.fill("x".repeat(2000));
  await expect(card.getByText("2,000 of 2,000")).toBeVisible();
  await expect(send(card)).toBeEnabled();
  await expect(text).toHaveAttribute("aria-invalid", "false");
  await text.fill("x".repeat(2001));
  await expect(card.getByText("2,001 of 2,000, 1 too many")).toBeVisible();
  await expect(send(card)).toBeDisabled();
  await expect(text).toHaveAttribute("aria-invalid", "true");
  await text.fill("");
  await expect(card.getByText(/of 2,000/)).toHaveCount(0);
  await expect(send(card)).toBeDisabled();
});

test("the drop choice warns before sending, and sending it fails the task when next worked", async ({
  page,
}, info) => {
  const sent = posts(page);
  await signIn(page, "/questions");
  const card = cardOf(page, "durations-parse");
  const warning = card.locator(".warning");
  await expect(warning).toBeHidden();
  await card.getByRole("button", { name: "Try again" }).click();
  await expect(field(card)).toHaveValue("Try again");
  await expect(warning).toBeHidden();

  await card.getByRole("button", { name: "Drop the task" }).click();
  await expect(field(card)).toHaveValue("Drop the task");
  await expect(warning).toBeVisible();
  await expect(warning).toHaveText("Sending this fails the task api when the run is next worked.");
  const above = await warning.boundingBox();
  const below = await send(card).boundingBox();
  expect((above?.y ?? 0) + (above?.height ?? 0)).toBeLessThanOrEqual(below?.y ?? 0);
  await expect(send(card)).toHaveAttribute("aria-describedby", /warning/);
  await inBoth(page, info, "questions-4-drop");

  await field(card).fill("Drop the task, please");
  await expect(warning).toBeHidden();
  await field(card).fill("drop the task");
  await expect(warning).toBeHidden();
  await field(card).fill("Drop the task");
  await expect(warning).toBeVisible();

  await send(card).click();
  await expect(sentBlock(card)).toContainText(DROPPED);
  await expect(live(page)).toHaveText(DROPPED);
  expect(((await (await sent[0]?.response())?.json()) as { drops: boolean }).drops).toBe(true);

  expect(await runWorked(ids.stuck)).toBe("incomplete");
  await page.goto(`/runs/${ids.stuck}`);
  await expect(page.getByRole("region", { name: "State" })).toContainText("incomplete");
  await expect(page.locator("article.card", { hasText: "Answered by" })).toContainText("failed");
});

test("any other answer to the controller's question goes on to the next attempt", async ({
  page,
}) => {
  const sent = posts(page);
  await signIn(page, "/questions");
  const card = cardOf(page, "durations-parse");
  await card.getByRole("button", { name: "Try again" }).click();
  await send(card).click();
  await expect(sentBlock(card)).toContainText(SENT);
  expect(((await (await sent[0]?.response())?.json()) as { drops: boolean }).drops).toBe(false);
  expect(await runWorked(ids.stuck)).toBe("publishing");
});

test("the 3000-character question wraps whole with no sideways scroll", async ({ page }, info) => {
  await signIn(page, "/questions");
  const card = cardOf(page, "config-loader");
  const text = card.locator(".q-text").first();
  await expect(text).toContainText("The configuration loader reads three files");
  expect(((await text.textContent()) ?? "").length).toBe(3000);
  const sizes = await text.evaluate((el) => ({
    clipped: el.scrollHeight - el.clientHeight,
    wide: el.scrollWidth - el.clientWidth,
    page: document.documentElement.scrollWidth - document.documentElement.clientWidth,
    card: (el.closest("article")?.scrollWidth ?? 0) - (el.closest("article")?.clientWidth ?? 0),
  }));
  expect(sizes).toEqual({ clipped: 0, wide: 0, page: 0, card: 0 });
  await card.scrollIntoViewIfNeeded();
  await inBoth(page, info, "questions-5-long");
});

test("nothing waiting says so in one sentence", async ({ page }, info) => {
  await seedEmpty();
  await signIn(page, "/questions");
  await expect(page.getByRole("heading", { name: "Nothing is waiting" })).toBeVisible();
  await expect(page.getByText("No run is waiting for an answer from you.")).toBeVisible();
  await expect(cards(page)).toHaveCount(0);
  await expect(page.locator(".badge")).toBeHidden();
  await expect(tabs(page).getByRole("link", { name: "Questions", exact: true })).toBeVisible();
  await inBoth(page, info, "questions-6-empty");
});
