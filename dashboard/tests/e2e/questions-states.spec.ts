import type { Route } from "@playwright/test";
import {
  answeredElsewhere,
  questionDamaged,
  runWorked,
  seedQuestions,
  type Asked,
} from "./backend.ts";
import {
  advanceUntil,
  advanceUntilRequest,
  expect,
  injectApi,
  quiesce,
  signIn,
  test,
} from "./helpers.ts";
import {
  SENT,
  BROKEN,
  tabs,
  cards,
  cardOf,
  field,
  send,
  sentBlock,
  live,
  answerUrl,
  posts,
  tabTo,
  inBoth,
  notBody,
} from "./questions-parts.ts";

let ids: Asked;

test.beforeEach(async () => {
  ids = await seedQuestions();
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
