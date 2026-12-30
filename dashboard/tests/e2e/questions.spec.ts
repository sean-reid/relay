import {
  runWorked,
  seedCombinedQuestion,
  seedEmpty,
  seedManyQuestions,
  seedQuestions,
  type Asked,
} from "./backend.ts";
import { advanceUntil, advanceUntilRequest, expect, quiesce, signIn, test } from "./helpers.ts";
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
  headingLevels,
  inBoth,
  noSkippedLevel,
  overflow,
  tall,
} from "./questions-parts.ts";

let ids: Asked;

test.beforeEach(async () => {
  ids = await seedQuestions();
});

test("the tab lists waiting questions oldest first and the tab bar counts them @layout", async ({
  page,
}, info) => {
  await signIn(page);
  await expect(page.locator(".badge")).toHaveText("4");
  await tabs(page).getByRole("link", { name: "Questions, 4 waiting", exact: true }).click();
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
  await expect(
    first.getByRole("heading", { name: "durations-weeks \u00b7 api", level: 2 }),
  ).toBeVisible();
  expect(noSkippedLevel(await headingLevels(page))).toBe(true);
  for (const project of ["durations-weeks", "iso-durations", "durations-parse", "config-loader"]) {
    await expect(
      page.getByRole("textbox", { name: new RegExp(`^Your answer ${project} \u00b7 api$`) }),
    ).toHaveCount(1);
  }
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
  for (const name of [
    "Follow the tests",
    "Follow the brief",
    "Accept both forms",
    "Stop this task",
  ]) {
    await tall(first.getByRole("button", { name }));
  }
  await tall(send(first));
  for (const name of ["Runs", "Questions", "Budget"]) {
    await tall(tabs(page).getByRole("link", { name: new RegExp(`^${name}`) }));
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
    tabs(page).getByRole("link", { name: "Questions, more than nine waiting", exact: true }),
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

test("the stop choice on the controller's question warns before sending, and sending it fails the task when next worked @layout", async ({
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

  await card.getByRole("button", { name: "Stop this task" }).click();
  await expect(field(card)).toHaveValue("Stop this task");
  await expect(warning).toBeVisible();
  await expect(warning).toHaveText("Sending this fails the task api when the run is next worked.");
  const above = await warning.boundingBox();
  const below = await send(card).boundingBox();
  expect((above?.y ?? 0) + (above?.height ?? 0)).toBeLessThanOrEqual(below?.y ?? 0);
  await expect(send(card)).toHaveAttribute("aria-describedby", /warning/);
  await inBoth(page, info, "questions-4-drop");

  await field(card).fill("Stop this task, please");
  await expect(warning).toBeHidden();
  await field(card).fill("Stop this task");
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

test("the stop choice on a worker's question warns, also when typed, and sending it fails the task @layout", async ({
  page,
}, info) => {
  const sent = posts(page);
  await signIn(page, "/questions");
  const card = cardOf(page, "durations-weeks");
  const warning = card.locator(".warning");
  await expect(warning).toBeHidden();
  await card.getByRole("button", { name: "Accept both forms" }).click();
  await expect(warning).toBeHidden();

  await card.getByRole("button", { name: "Stop this task" }).click();
  await expect(field(card)).toHaveValue("Stop this task");
  await expect(warning).toBeVisible();
  await expect(warning).toHaveText("Sending this fails the task api when the run is next worked.");
  await expect(send(card)).toHaveAttribute("aria-describedby", /warning/);
  await inBoth(page, info, "questions-5-stop-warning");

  await field(card).fill("Stop this task, please");
  await expect(warning).toBeHidden();
  await field(card).fill("");
  await field(card).pressSequentially("Stop this task");
  await expect(warning).toBeVisible();

  await send(card).click();
  await expect(sentBlock(card)).toContainText(DROPPED);
  expect(((await (await sent[0]?.response())?.json()) as { drops: boolean }).drops).toBe(true);

  expect(await runWorked(ids.choices)).toBe("incomplete");
  await page.goto(`/runs/${ids.choices}`);
  await expect(page.getByRole("region", { name: "State" })).toContainText("incomplete");
});

test("the stop label typed in another case or with spaces warns and is sent as the exact label", async ({
  page,
}) => {
  const sent = posts(page);
  await signIn(page, "/questions");
  const card = cardOf(page, "durations-weeks");
  await field(card).fill("  stop THIS task\n");
  await expect(card.locator(".warning")).toBeVisible();
  await field(card).fill("please stop this task");
  await expect(card.locator(".warning")).toBeHidden();
  await field(card).fill("  stop THIS task\n");
  await send(card).click();
  await expect(sentBlock(card)).toContainText(DROPPED);
  expect(JSON.parse(sent[0]?.postData() ?? "{}")).toEqual({
    answer: "Stop this task",
    expected_version: 0,
  });
  expect(((await (await sent[0]?.response())?.json()) as { drops: boolean }).drops).toBe(true);
});

test("a question stored without the stop choice still warns when its label is typed", async ({
  page,
}) => {
  await signIn(page, "/questions");
  const card = cardOf(page, "iso-durations");
  await expect(card.locator(".warning")).toBeHidden();
  await field(card).fill("Stop this task");
  await expect(card.locator(".warning")).toBeVisible();
  await field(card).fill("Yes, accept lower-case unit letters.");
  await expect(card.locator(".warning")).toBeHidden();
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

test("the 3000-character question is cut to 12 lines with a button, and opens whole @layout", async ({
  page,
}, info) => {
  await page.clock.install();
  await signIn(page, "/questions");
  const card = cardOf(page, "config-loader");
  const text = card.locator(".q-text").first();
  const toggle = card.getByRole("button", { name: /^Show (all|less) for / });
  await expect(text).toContainText("The configuration loader reads three files");
  expect(((await text.textContent()) ?? "").length).toBe(3000);
  await expect(toggle).toHaveText("Show all");
  await expect(toggle).toHaveAccessibleName("Show all for config-loader \u00b7 api");
  await expect(toggle).toHaveAttribute("aria-expanded", "false");
  await expect(toggle).toHaveAttribute("aria-controls", /question-.*-q$/);
  await tall(toggle);
  const cut = await text.evaluate((el) => ({
    lines: el.clientHeight / Number.parseFloat(getComputedStyle(el).lineHeight),
    hidden: el.scrollHeight - el.clientHeight,
  }));
  expect(cut.lines).toBeLessThanOrEqual(12.5);
  expect(cut.hidden).toBeGreaterThan(0);
  const size = page.viewportSize()?.height ?? 0;
  const top = (await card.boundingBox())?.y ?? 0;
  const box = (await field(card).boundingBox())?.y ?? 0;
  expect(box - top).toBeLessThan(size * 1.8);
  await card.scrollIntoViewIfNeeded();
  await inBoth(page, info, "questions-5-long-clamped");

  await toggle.click();
  await expect(toggle).toHaveText("Show less");
  await expect(toggle).toHaveAccessibleName("Show less for config-loader \u00b7 api");
  await expect(toggle).toHaveAttribute("aria-expanded", "true");
  await tall(toggle);
  const whole = await text.evaluate((el) => ({
    clipped: el.scrollHeight - el.clientHeight,
    wide: el.scrollWidth - el.clientWidth,
    page: document.documentElement.scrollWidth - document.documentElement.clientWidth,
    card: (el.closest("article")?.scrollWidth ?? 0) - (el.closest("article")?.clientWidth ?? 0),
  }));
  expect(whole).toEqual({ clipped: 0, wide: 0, page: 0, card: 0 });
  await inBoth(page, info, "questions-5-long-open");

  await advanceUntilRequest(page, (url) => url.pathname === "/questions");
  await quiesce(page);
  await expect(toggle).toHaveText("Show less");
  await toggle.click();
  await expect(toggle).toHaveText("Show all");
  await expect(toggle).toHaveAttribute("aria-expanded", "false");
});

test("a question that fits is never cut and has no button", async ({ page }) => {
  await signIn(page, "/questions");
  await expect(cards(page)).toHaveCount(4);
  for (const project of ["durations-weeks", "iso-durations", "durations-parse"]) {
    const card = cardOf(page, project);
    await expect(card.getByRole("button", { name: /^Show (all|less)/ })).toHaveCount(0);
    const text = card.locator(".q-text").first();
    expect(await text.evaluate((el) => el.scrollHeight - el.clientHeight)).toBeLessThanOrEqual(1);
  }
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

test("a run blocked on its combined check is under Needs you and can be cancelled @layout", async ({
  page,
}, info) => {
  const { combined } = await seedCombinedQuestion();
  await signIn(page);
  await expect(page.getByRole("heading", { name: /^Needs you/ })).toBeVisible();
  await expect(page.getByText("1 question waits for your answer, on api.")).toBeVisible();

  await tabs(page).getByRole("link", { name: "Questions, 1 waiting", exact: true }).click();
  const card = cardOf(page, "durations-combined");
  await expect(card).toContainText("The combined check was cut short 1 times in a row");
  await expect(card).toContainText("api-has-reach 30 s");
  await card.getByRole("button", { name: "Cancel the run" }).click();
  await expect(card).toContainText("Sending this cancels the run when it is next worked.");
  expect((await overflow(page, "article.question")).page).toBeLessThanOrEqual(0);
  await inBoth(page, info, "questions-combined");

  await send(card).click();
  await expect(sentBlock(card)).toContainText("The run will be cancelled");
  expect(await runWorked(combined)).toBe("cancelled");
});
