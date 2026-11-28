import type { Locator, Page, Request, Route, TestInfo } from "@playwright/test";
import {
  answeredElsewhere,
  questionDamaged,
  runWorked,
  seedEmpty,
  seedManyQuestions,
  seedQuestions,
  type Asked,
} from "./backend.ts";
import {
  advanceUntil,
  advanceUntilRequest,
  expect,
  expectAccessible,
  injectApi,
  quiesce,
  shot,
  signIn,
  test,
} from "./helpers.ts";

let ids: Asked;

test.beforeEach(async () => {
  ids = await seedQuestions();
});

const SENT = "Answer recorded. The run continues when the controller next works it.";
const DROPPED = "Answer recorded. The task will be failed when the run is next worked.";
const BROKEN = "The store did not answer in time; try again.";

const tabs = (page: Page) => page.getByRole("navigation", { name: "Primary" });
const cards = (page: Page) => page.locator("article.question");
const cardOf = (page: Page, project: string) => cards(page).filter({ hasText: project });
const field = (card: Locator) => card.getByLabel("Your answer");
const send = (card: Locator) => card.getByRole("button", { name: "Send", exact: true });
const sentBlock = (card: Locator) => card.locator("[data-key^='sent:']");
const live = (page: Page) => page.locator("[aria-live='polite']");
const answerUrl = "**/runs/*/questions/*/answer";

function posts(page: Page): Request[] {
  const seen: Request[] = [];
  page.on("request", (request) => {
    if (request.method() === "POST" && request.url().endsWith("/answer")) seen.push(request);
  });
  return seen;
}

async function tabTo(page: Page, key: string): Promise<void> {
  for (let presses = 0; presses < 80; presses += 1) {
    const at = await page.evaluate(() => document.activeElement?.getAttribute("data-key") ?? "");
    if (at === key) return;
    await page.keyboard.press("Tab");
  }
  throw new Error(`Tab never reached ${key}`);
}

/** A screenshot and an axe pass in light, then the same in dark; 768 keeps the axe passes only. */
async function inBoth(page: Page, info: TestInfo, name: string): Promise<void> {
  for (const scheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    if (info.project.name !== "w768") await shot(page, info, `${name}-${scheme}`);
    await expectAccessible(page);
  }
  await page.emulateMedia({ colorScheme: "light" });
}

async function notBody(page: Page): Promise<void> {
  await expect
    .poll(() => page.evaluate(() => document.activeElement === document.body))
    .toBe(false);
}

async function overflow(page: Page, selector: string): Promise<{ page: number; box: number }> {
  return page.evaluate((query) => {
    const el = document.querySelector<HTMLElement>(query);
    return {
      page: document.documentElement.scrollWidth - document.documentElement.clientWidth,
      box: el ? el.scrollWidth - el.clientWidth : -1,
    };
  }, selector);
}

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

test("an answer that was given elsewhere reloads the list without an error", async ({ page }) => {
  await signIn(page, "/questions");
  await expect(cards(page)).toHaveCount(4);
  await answeredElsewhere(ids.plain, "api-1-1", "Done already");
  const statuses: number[] = [];
  page.on("response", (response) => {
    if (response.request().method() === "POST" && response.url().endsWith("/answer")) {
      statuses.push(response.status());
    }
  });
  const card = cardOf(page, "iso-durations");
  await field(card).fill("Mine");
  await send(card).click();
  await expect.poll(() => statuses).toEqual([409]);

  await expect(cards(page)).toHaveCount(3);
  await expect(card).toHaveCount(0);
  await expect(page.locator(".notice, .banner, [role='alert']")).toHaveCount(0);
  await expect(live(page)).toHaveText("That question was already answered. The list was reloaded.");
  await expect(cards(page).first()).toBeFocused();
  await expect(page.getByText("3 questions waiting")).toBeVisible();
});

test("a 503 shows the notice, keeps the text, and Try again sends it", async ({ page }, info) => {
  const typed = "Follow the brief, and add a note to the tests.";
  let calls = 0;
  await injectApi(
    page,
    answerUrl,
    503,
    { error: { code: "store_unavailable", message: BROKEN } },
    { "Retry-After": "7" },
    () => {
      calls += 1;
    },
  );
  const sent = posts(page);
  await signIn(page, "/questions");
  const card = cardOf(page, "durations-weeks");
  await field(card).fill(typed);
  await send(card).click();

  await expect(card.getByRole("heading", { name: "The API had an error" })).toBeVisible();
  await expect(card.getByText(BROKEN)).toBeVisible();
  await expect(card.locator("[data-key^='error:']")).toBeFocused();
  await expect(field(card)).toHaveValue(typed);
  await expect(send(card)).toBeEnabled();
  await expect(live(page)).toContainText("The answer was not sent.");
  expect(calls).toBe(1);
  await inBoth(page, info, "questions-7-failed");

  await page.unroute(answerUrl);
  await card.getByRole("button", { name: "Try again" }).click();
  await expect(sentBlock(card)).toContainText(typed);
  expect(
    sent.map((request) => (JSON.parse(request.postData() ?? "{}") as { answer: string }).answer),
  ).toEqual([typed, typed]);
  await expect(page.getByRole("heading", { name: "The API had an error" })).toHaveCount(0);
});

test("the keyboard alone answers a question with a choice and one with text", async ({ page }) => {
  const sent = posts(page);
  await signIn(page, "/questions");
  await expect(cards(page)).toHaveCount(4);
  const choices = cardOf(page, "durations-weeks");
  await tabTo(page, `choice:${ids.choices}/api-1-1:1`);
  await page.keyboard.press("Enter");
  await expect(field(choices)).toHaveValue("Follow the brief");
  await expect(send(choices)).toBeFocused();
  expect(sent).toHaveLength(0);
  await page.keyboard.press("Enter");
  await expect(sentBlock(choices)).toBeFocused();
  expect(sent).toHaveLength(1);

  const plain = cardOf(page, "iso-durations");
  await tabTo(page, `text:${ids.plain}/api-1-1`);
  await page.keyboard.type("Yes please");
  await page.keyboard.press("Tab");
  await expect(send(plain)).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(sentBlock(plain)).toBeFocused();
  expect(sent).toHaveLength(2);
});

test("a double click on Send sends one request", async ({ page }) => {
  const sent = posts(page);
  await signIn(page, "/questions");
  const card = cardOf(page, "durations-weeks");
  await card.getByRole("button", { name: "Follow the tests" }).click();
  await send(card).dblclick();
  await expect(sentBlock(card)).toBeVisible();
  await quiesce(page);
  expect(sent).toHaveLength(1);
});

test("Enter held down on Send sends once", async ({ page }) => {
  const sent = posts(page);
  await signIn(page, "/questions");
  const card = cardOf(page, "durations-weeks");
  await card.getByRole("button", { name: "Follow the tests" }).click();
  await expect(send(card)).toBeFocused();
  await page.keyboard.down("Enter");
  for (let repeat = 0; repeat < 6; repeat += 1) await page.keyboard.down("Enter");
  await page.keyboard.up("Enter");
  await expect(sentBlock(card)).toBeVisible();
  await quiesce(page);
  expect(sent).toHaveLength(1);
});

test("Enter held down on a choice only fills the text", async ({ page }) => {
  const sent = posts(page);
  await signIn(page, "/questions");
  const card = cardOf(page, "durations-weeks");
  await tabTo(page, `choice:${ids.choices}/api-1-1:0`);
  await page.keyboard.down("Enter");
  for (let repeat = 0; repeat < 6; repeat += 1) await page.keyboard.down("Enter");
  await page.keyboard.up("Enter");
  await expect(field(card)).toHaveValue("Follow the tests");
  await quiesce(page);
  expect(sent).toHaveLength(0);
});

test("a poll that began before the answer returned cannot undo it", async ({ page }) => {
  await page.clock.install();
  await signIn(page, "/questions");
  const config = await page.evaluate(async () => {
    const response = await fetch("/config.json");
    return (await response.json()) as { apiUrl: string };
  });
  let release: () => void = () => undefined;
  const held = new Promise<void>((resolve) => {
    release = resolve;
  });
  let armed = false;
  let delayed = false;
  await page.route(new RegExp(`^${config.apiUrl}/questions\\?`), async (route: Route) => {
    if (!armed || delayed || route.request().method() !== "GET") {
      await route.continue();
      return;
    }
    delayed = true;
    const real = await route.fetch();
    await held;
    await route.fulfill({
      response: real,
      headers: { ...real.headers(), "Access-Control-Allow-Origin": "*" },
    });
  });
  armed = true;
  await advanceUntilRequest(page, (url) => url.pathname === "/questions");
  await expect.poll(() => delayed).toBe(true);

  const card = cardOf(page, "durations-weeks");
  await card.getByRole("button", { name: "Follow the brief" }).click();
  await send(card).click();
  await expect(sentBlock(card)).toBeVisible();
  release();
  await quiesce(page);
  await expect(sentBlock(card)).toContainText(SENT);
  await expect(send(card)).toHaveCount(0);
  await expect(page.locator(".badge")).toHaveText("3");
  await expect(page.getByText("3 questions waiting")).toBeVisible();
});

test("typed text and focus survive a poll", async ({ page }) => {
  await page.clock.install();
  await signIn(page, "/questions");
  const card = cardOf(page, "iso-durations");
  await field(card).click();
  await page.keyboard.type("half an answer");
  await advanceUntilRequest(page, (url) => url.pathname === "/questions");
  await quiesce(page);
  await expect(field(card)).toBeFocused();
  await expect(field(card)).toHaveValue("half an answer");
});

test("focus never falls to the page body across the card's moves", async ({ page }) => {
  await page.clock.install();
  await signIn(page, "/questions");
  const card = cardOf(page, "durations-weeks");
  await card.getByRole("button", { name: "Follow the brief" }).click();
  await notBody(page);
  await expect(send(card)).toBeFocused();
  await send(card).click();
  await notBody(page);
  await expect(sentBlock(card)).toBeFocused();
  await advanceUntil(page, async () => (await cards(page).count()) === 3);
  await notBody(page);
  for (const project of ["iso-durations", "durations-parse", "config-loader"]) {
    const next = cardOf(page, project);
    await field(next).fill("ok");
    await send(next).click();
    await notBody(page);
    await advanceUntil(page, async () => (await next.count()) === 0);
    await notBody(page);
  }
  await expect(page.getByRole("heading", { name: "Nothing is waiting" })).toBeFocused();
});

test("answers are text: markup in an answer is shown, never run", async ({ page }) => {
  const markup = `<img src=x onerror="window.__hit=1"><b>bold</b>`;
  await signIn(page, "/questions");
  const card = cardOf(page, "iso-durations");
  await field(card).fill(markup);
  await send(card).click();
  await expect(sentBlock(card)).toContainText(markup);
  await expect(card.locator("img, b")).toHaveCount(0);
  expect(
    await page.evaluate(() => (window as unknown as { __hit?: number }).__hit),
  ).toBeUndefined();

  await page.goto(`/runs/${ids.plain}`);
  await expect(page.locator(".asks .given .q-text")).toHaveText(markup);
  await expect(page.locator(".asks img, .asks b")).toHaveCount(0);
});

test("a question that cannot be read is counted in one line", async ({ page }, info) => {
  await questionDamaged(ids.plain, "api-1-1");
  await signIn(page, "/questions");
  await expect(cards(page)).toHaveCount(3);
  const line = `1 question could not be read, on run ${ids.plain.slice(0, 8)}.`;
  await expect(page.locator("[data-key='damaged']")).toHaveText(line);
  await inBoth(page, info, "questions-8-damaged");
  await page.goto(`/runs/${ids.plain}`);
  await expect(page.locator("[data-key='damaged']")).toHaveText(line);
});

test("run detail shows each task's questions with their answers, and links a waiting one", async ({
  page,
}, info) => {
  await answeredElsewhere(ids.choices, "api-1-1", "Follow the brief");
  expect(await runWorked(ids.choices)).toBe("publishing");
  await signIn(page, `/runs/${ids.choices}`);
  const asks = page.locator(".asks");
  await expect(asks).toHaveCount(1);
  await expect(asks).toContainText("The brief says a duration may mix weeks");
  await expect(asks).toContainText("Conflicting instructions");
  await expect(asks).toContainText(/Answered by owner · /);
  await expect(asks.locator(".given .q-text")).toHaveText("Follow the brief");
  await inBoth(page, info, "questions-9-run-detail");

  await page.goto(`/runs/${ids.plain}`);
  await expect(asks).toContainText("Waiting for your answer.");
  await inBoth(page, info, "questions-10-run-detail-waiting");
  await page.getByRole("link", { name: "Answer it on the Questions tab" }).click();
  await expect(page).toHaveURL(new RegExp(`/questions#question-${ids.plain}-api-1-1$`));
  await expect(page.locator(`[id='question-${ids.plain}-api-1-1']`)).toBeFocused();
  await expect(tabs(page).getByRole("link", { name: /^Questions/ })).toHaveAttribute(
    "aria-current",
    "page",
  );
});
