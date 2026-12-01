import type { Page, Route } from "@playwright/test";
import { answeredElsewhere, questionDamaged, seedQuestions, type Asked } from "./backend.ts";
import {
  advanceUntil,
  advanceUntilRequest,
  expect,
  injectApi,
  quiesce,
  signIn,
  test,
  realPollInterval,
} from "./helpers.ts";
import {
  BROKEN,
  SENT,
  answerUrl,
  cardOf,
  cards,
  field,
  holdAnswers,
  live,
  posts,
  listUrl,
  send,
  sendButton,
  sentBlock,
  tabTo,
  tabs,
} from "./questions-parts.ts";

let ids: Asked;

test.beforeEach(async ({ page }) => {
  await realPollInterval(page);
  ids = await seedQuestions();
});

async function pickChoice(page: Page, project: string, text: string): Promise<void> {
  await cardOf(page, project).getByRole("button", { name: text }).click();
}

test("a double click on Send sends one request while the answer is in flight", async ({ page }) => {
  const held = await holdAnswers(page);
  const sent = posts(page);
  await signIn(page, "/questions");
  const card = cardOf(page, "durations-weeks");
  await pickChoice(page, "durations-weeks", "Follow the tests");
  await send(card).dblclick();
  await expect.poll(held.sent).toBe(1);
  await expect(sendButton(card)).toHaveAttribute("aria-disabled", "true");
  await quiesce(page);
  expect(held.sent()).toBe(1);
  expect(sent).toHaveLength(1);
  held.release();
  await expect(sentBlock(card)).toBeVisible();
  expect(sent).toHaveLength(1);
});

test("Enter held down on Send sends one request while the answer is in flight", async ({
  page,
}) => {
  const held = await holdAnswers(page);
  await signIn(page, "/questions");
  const card = cardOf(page, "durations-weeks");
  await pickChoice(page, "durations-weeks", "Follow the tests");
  await expect(send(card)).toBeFocused();
  await page.keyboard.down("Enter");
  await expect.poll(held.sent).toBe(1);
  for (let repeat = 0; repeat < 6; repeat += 1) await page.keyboard.down("Enter");
  await page.keyboard.up("Enter");
  await quiesce(page);
  expect(held.sent()).toBe(1);
  held.release();
  await expect(sentBlock(card)).toBeVisible();
  expect(held.sent()).toBe(1);
});

test("Enter held down on a choice fills the text and does not reach Send", async ({ page }) => {
  const held = await holdAnswers(page);
  await signIn(page, "/questions");
  const card = cardOf(page, "durations-weeks");
  await tabTo(page, `choice:${ids.choices}/api-1-1:0`);
  await page.keyboard.down("Enter");
  await expect(send(card)).toBeFocused();
  for (let repeat = 0; repeat < 6; repeat += 1) await page.keyboard.down("Enter");
  await page.keyboard.up("Enter");
  await expect(field(card)).toHaveValue("Follow the tests");
  await quiesce(page);
  expect(held.sent()).toBe(0);
  await expect(sentBlock(card)).toHaveCount(0);
});

test("a choice pressed while the answer is in flight changes nothing", async ({ page }) => {
  const held = await holdAnswers(page);
  const sent = posts(page);
  await signIn(page, "/questions");
  const card = cardOf(page, "durations-weeks");
  await pickChoice(page, "durations-weeks", "Follow the tests");
  await send(card).click();
  await expect.poll(held.sent).toBe(1);
  await expect(sendButton(card)).toHaveAttribute("aria-busy", "true");

  await pickChoice(page, "durations-weeks", "Cancel this task");
  await expect(field(card)).toHaveValue("Follow the tests");
  await expect(sendButton(card)).toHaveAttribute("aria-busy", "true");
  await quiesce(page);
  expect(held.sent()).toBe(1);

  held.release();
  await expect(sentBlock(card)).toContainText("Follow the tests");
  await expect(sentBlock(card)).not.toContainText("Cancel this task");
  expect(sent).toHaveLength(1);
  expect(JSON.parse(sent[0]?.postData() ?? "{}")).toMatchObject({ answer: "Follow the tests" });
});

/** Holds the first list response that starts after `arm`, and hands it back changed by `edit`. */
async function holdNextList(
  page: Page,
  edit: (body: { items: { question: { version: number } }[] }) => unknown = (body) => body,
): Promise<{ arm: () => void; started: () => boolean; release: () => void }> {
  let release: () => void = () => undefined;
  const gate = new Promise<void>((resolve) => {
    release = resolve;
  });
  let armed = false;
  let delayed = false;
  await page.route(listUrl, async (route: Route) => {
    if (!armed || delayed || route.request().method() !== "GET") {
      await route.continue();
      return;
    }
    delayed = true;
    const real = await route.fetch();
    const body = (await real.json()) as { items: { question: { version: number } }[] };
    await gate;
    await route.fulfill({
      response: real,
      json: edit(body),
      headers: { ...real.headers(), "Access-Control-Allow-Origin": "*" },
    });
  });
  return {
    arm: () => {
      armed = true;
    },
    started: () => delayed,
    release,
  };
}

test("a list read that began before an answer failed cannot bring back the old version", async ({
  page,
}) => {
  await page.clock.install();
  await signIn(page, "/questions");
  const stale = await holdNextList(page, (body) => ({
    ...body,
    items: body.items.map((item) => ({
      ...item,
      question: { ...item.question, version: 99 },
    })),
  }));
  stale.arm();
  await advanceUntilRequest(page, listUrl);
  await expect.poll(stale.started).toBe(true);

  let failures = 0;
  await injectApi(
    page,
    answerUrl,
    503,
    { error: { code: "store_unavailable", message: BROKEN } },
    {},
    () => {
      failures += 1;
    },
  );
  const sent = posts(page);
  const card = cardOf(page, "durations-weeks");
  await pickChoice(page, "durations-weeks", "Follow the brief");
  await send(card).click();
  await expect(card.getByText(BROKEN)).toBeVisible();
  expect(failures).toBe(1);

  stale.release();
  await quiesce(page);
  await page.unroute(answerUrl);
  await card.getByRole("button", { name: "Try again" }).click();
  await expect(sentBlock(card)).toContainText(SENT);
  const versions = sent.map(
    (request) =>
      (JSON.parse(request.postData() ?? "{}") as { expected_version: number }).expected_version,
  );
  expect(versions.at(-1)).toBe(0);
});

test("an older list read that lands last cannot bring back a question answered elsewhere", async ({
  page,
}) => {
  await page.clock.install();
  await signIn(page, "/questions");
  await expect(cards(page)).toHaveCount(4);
  await answeredElsewhere(ids.plain, "api-1-1", "Done already");
  const older = await holdNextList(page);
  older.arm();

  const card = cardOf(page, "iso-durations");
  await field(card).fill("Mine");
  await send(card).click();
  await expect.poll(older.started).toBe(true);

  await answeredElsewhere(ids.choices, "api-1-1", "Done too");
  await advanceUntilRequest(page, listUrl);
  await expect(cards(page)).toHaveCount(2);
  await expect(cardOf(page, "durations-weeks")).toHaveCount(0);

  older.release();
  await quiesce(page);
  await expect(cards(page)).toHaveCount(2);
  await expect(cardOf(page, "durations-weeks")).toHaveCount(0);
  await expect(page.getByText("2 questions waiting")).toBeVisible();
  await expect(live(page)).toHaveText("That question was already answered. The list was reloaded.");
});

test("two answers in a row are each announced, even in the same words", async ({ page }) => {
  await signIn(page, "/questions");
  await expect(cards(page)).toHaveCount(4);
  await page.evaluate(() => {
    const region = document.querySelector("[aria-live='polite']");
    const added: string[] = [];
    (window as unknown as { __said: string[] }).__said = added;
    new MutationObserver((records) => {
      for (const record of records) {
        for (const node of record.addedNodes) {
          if (node instanceof HTMLElement) added.push(node.textContent);
        }
      }
    }).observe(region as Node, { childList: true });
  });
  for (const [project, text] of [
    ["iso-durations", "First"],
    ["config-loader", "Second"],
  ] as const) {
    const card = cardOf(page, project);
    await field(card).fill(text);
    await send(card).click();
    await expect(sentBlock(card)).toBeVisible();
  }
  const said = await page.evaluate(() => (window as unknown as { __said: string[] }).__said);
  expect(said.filter((line) => line === SENT)).toHaveLength(2);
  await expect(live(page)).toHaveText(SENT);
});

test("an API without the questions route says so once and stops asking", async ({ page }) => {
  await page.clock.install();
  let calls = 0;
  await injectApi(
    page,
    listUrl,
    404,
    { error: { code: "not_found", message: "There is no such route." } },
    {},
    () => {
      calls += 1;
    },
  );
  await signIn(page, "/questions");
  await expect(
    page.getByRole("heading", { name: "This API does not list questions yet" }),
  ).toBeVisible();
  await expect(page.getByRole("link", { name: "Back to runs" })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Try again" })).toHaveCount(0);
  await expect(page.locator(".badge")).toBeHidden();
  for (let turn = 0; turn < 4; turn += 1) await page.clock.fastForward(60_000);
  await quiesce(page);
  expect(calls).toBe(1);
});

test("a question changed since it was read says so, and a failed reload is not called a reload", async ({
  page,
}) => {
  await injectApi(
    page,
    answerUrl,
    409,
    { error: { code: "stale_version", message: "The record moved since it was read." } },
    {},
  );
  await signIn(page, "/questions");
  const card = cardOf(page, "iso-durations");
  await field(card).fill("Mine");
  await send(card).click();
  await expect(live(page)).toHaveText("That question changed. The list was reloaded.");
  await expect(cards(page)).toHaveCount(4);
  await expect(page.locator(".notice, [role='alert']")).toHaveCount(0);

  await injectApi(
    page,
    listUrl,
    503,
    { error: { code: "store_unavailable", message: BROKEN } },
    {},
  );
  await field(card).fill("Again");
  await send(card).click();
  await expect(live(page)).toHaveText("That question changed. The list could not be reloaded yet.");
});

test("a question that cannot be read says so and drops out of the list", async ({ page }) => {
  await signIn(page, "/questions");
  await expect(cards(page)).toHaveCount(4);
  await questionDamaged(ids.plain, "api-1-1");
  const card = cardOf(page, "iso-durations");
  await field(card).fill("Mine");
  await send(card).click();
  await expect(live(page)).toHaveText(
    "That question could not be read, so it cannot be answered here. The list was reloaded.",
  );
  await expect(cards(page)).toHaveCount(3);
  await expect(page.locator("[data-key='damaged']")).toContainText("1 question could not be read");
  await expect(page.locator("[role='alert']")).toHaveCount(0);
});

test("the tab count follows next through an empty first page", async ({ page }) => {
  await page.route(listUrl, async (route) => {
    if (route.request().method() !== "GET") {
      await route.continue();
      return;
    }
    const url = new URL(route.request().url());
    const later = url.searchParams.has("before");
    url.searchParams.delete("before");
    const real = await route.fetch({ url: url.toString() });
    const body = (await real.json()) as { items: unknown[]; next: string | null };
    const json = later
      ? { ...body, items: body.items.slice(0, 2), next: null }
      : { ...body, items: [], next: "second" };
    await route.fulfill({
      response: real,
      json,
      headers: { ...real.headers(), "Access-Control-Allow-Origin": "*" },
    });
  });
  await signIn(page, "/");
  await expect(page.locator(".badge")).toHaveText("2");
  await expect(
    page
      .getByRole("navigation", { name: "Primary" })
      .getByRole("link", { name: "Questions, 2 waiting", exact: true }),
  ).toBeVisible();
});

test("an API that stops answering the questions route loses its tab count and is asked once more", async ({
  page,
}) => {
  await page.clock.install();
  await signIn(page, "/");
  await expect(page.locator(".badge")).toHaveText("4");
  let calls = 0;
  await injectApi(
    page,
    listUrl,
    404,
    { error: { code: "not_found", message: "There is no such route." } },
    {},
    () => {
      calls += 1;
    },
  );
  await advanceUntil(page, async () => (await page.locator(".badge").isHidden()) && calls > 0);
  await expect(page.locator(".badge")).toBeHidden();
  for (let turn = 0; turn < 4; turn += 1) await page.clock.fastForward(60_000);
  await quiesce(page);
  expect(calls).toBe(1);
});

test("a tab count that began on another screen cannot overwrite the Questions screen's", async ({
  page,
}) => {
  const first = await holdNextList(page);
  first.arm();
  await signIn(page, "/");
  await expect.poll(first.started).toBe(true);
  await answeredElsewhere(ids.plain, "api-1-1", "Done already");
  await tabs(page)
    .getByRole("link", { name: /^Questions/ })
    .click();
  await expect(cards(page)).toHaveCount(3);
  await expect(page.locator(".badge")).toHaveText("3");
  first.release();
  await quiesce(page);
  await expect(page.locator(".badge")).toHaveText("3");
  await expect(
    tabs(page).getByRole("link", { name: "Questions, 3 waiting", exact: true }),
  ).toBeVisible();
});

test("five empty pages with more behind them show the tab count as more than nine", async ({
  page,
}) => {
  await page.route(listUrl, async (route) => {
    if (route.request().method() !== "GET") {
      await route.continue();
      return;
    }
    const url = new URL(route.request().url());
    const cursor = String(Number(url.searchParams.get("before") ?? "0") + 1);
    url.searchParams.delete("before");
    const real = await route.fetch({ url: url.toString() });
    const body = (await real.json()) as { items: unknown[] };
    await route.fulfill({
      response: real,
      json: { ...body, items: [], next: cursor },
      headers: { ...real.headers(), "Access-Control-Allow-Origin": "*" },
    });
  });
  await signIn(page, "/");
  await expect(page.locator(".badge")).toHaveText("9+");
  await expect(
    tabs(page).getByRole("link", { name: "Questions, more than nine waiting", exact: true }),
  ).toBeVisible();
});

test("the tab count comes back after the route does, without a reload", async ({ page }) => {
  let broken = true;
  await page.route(listUrl, async (route) => {
    if (broken && route.request().method() === "GET") {
      await route.fulfill({
        status: 404,
        contentType: "application/json",
        headers: { "Access-Control-Allow-Origin": "*" },
        body: JSON.stringify({ error: { code: "not_found", message: "There is no such route." } }),
      });
      return;
    }
    await route.continue();
  });
  await signIn(page, "/");
  await expect(page.locator(".badge")).toBeHidden();
  broken = false;
  await tabs(page)
    .getByRole("link", { name: /^Questions/ })
    .click();
  await expect(cards(page)).toHaveCount(4);
  await expect(page.locator(".badge")).toHaveText("4");
  await answeredElsewhere(ids.plain, "api-1-1", "Done already");
  await tabs(page).getByRole("link", { name: "Runs" }).click();
  await expect(page.locator(".badge")).toHaveText("3");
});

test("pages left unread are not called nothing waiting", async ({ page }) => {
  await page.route(listUrl, async (route) => {
    if (route.request().method() !== "GET") {
      await route.continue();
      return;
    }
    const url = new URL(route.request().url());
    const cursor = String(Number(url.searchParams.get("before") ?? "0") + 1);
    url.searchParams.delete("before");
    const real = await route.fetch({ url: url.toString() });
    const body = (await real.json()) as { items: unknown[] };
    await route.fulfill({
      response: real,
      json: { ...body, items: [], next: cursor },
      headers: { ...real.headers(), "Access-Control-Allow-Origin": "*" },
    });
  });
  await signIn(page, "/questions");
  await expect(page.getByText("More questions are waiting than this page shows.")).toBeVisible();
  await expect(page.getByRole("heading", { name: "Nothing is waiting" })).toHaveCount(0);
});
