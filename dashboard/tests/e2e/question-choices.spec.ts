import type { Locator, Page, TestInfo } from "@playwright/test";
import { seedInlineQuestion, seedQuestions } from "./backend.ts";
import { expect, quiesce, signIn, test } from "./helpers.ts";
import {
  cardOf,
  cards,
  field,
  inBoth,
  overflow,
  posts,
  send,
  sentBlock,
  tall,
} from "./questions-parts.ts";

const choiceButtons = (card: Locator) => card.locator(".choices button");

/** Each choice sits alone on its row: same left edge, one below the next, none cut off. */
async function onePerRow(card: Locator): Promise<void> {
  const boxes = await choiceButtons(card).evaluateAll((all) =>
    all.map((el) => {
      const { left, right, top, bottom } = el.getBoundingClientRect();
      return { left, right, top, bottom, clipped: el.scrollWidth > el.clientWidth };
    }),
  );
  expect(boxes.length).toBeGreaterThan(1);
  for (const [at, box] of boxes.entries()) {
    expect(box.left).toBeCloseTo(boxes[0]?.left ?? 0, 0);
    expect(box.right).toBeCloseTo(boxes[0]?.right ?? 0, 0);
    expect(box.clipped).toBe(false);
    if (at > 0) expect(box.top).toBeGreaterThanOrEqual(boxes[at - 1]?.bottom ?? 0);
  }
}

async function cardShots(page: Page, card: Locator, info: TestInfo, name: string): Promise<void> {
  for (const scheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await card.screenshot({ path: `screenshots/${info.project.name}/${name}-${scheme}.png` });
  }
  await page.emulateMedia({ colorScheme: "light" });
}

test.describe("a question with choices", () => {
  test.beforeEach(async () => {
    await seedQuestions();
  });

  test("shows each as a tall button on its own row, and a tap fills the answer @layout", async ({
    page,
  }, info) => {
    await page.clock.install();
    const sent = posts(page);
    await signIn(page, "/questions");
    const card = cardOf(page, "durations-weeks");
    await expect(choiceButtons(card)).toHaveText([
      "Follow the tests",
      "Follow the brief",
      "Accept both forms",
      "Stop this task",
    ]);
    for (const button of await choiceButtons(card).all()) await tall(button);
    await onePerRow(card);
    expect((await overflow(page, "article.question")).page).toBeLessThanOrEqual(0);
    await cardShots(page, card, info, "question-choices-card");
    await cardShots(page, card, info, "question-stop-card");

    await choiceButtons(card).nth(1).click();
    await expect(field(card)).toHaveValue("Follow the brief");
    await expect(send(card)).toBeFocused();
    await quiesce(page);
    expect(sent).toHaveLength(0);

    await send(card).click();
    await expect(sentBlock(card)).toBeVisible();
    expect(sent).toHaveLength(1);
    expect(JSON.parse(sent[0]?.postData() ?? "{}")).toEqual({
      answer: "Follow the brief",
      expected_version: 0,
    });
  });
});

test.describe("the stop choice", () => {
  test.beforeEach(async () => {
    await seedQuestions();
  });

  test("is the last button, set apart as the destructive one, on a worker's question @layout", async ({
    page,
  }) => {
    await signIn(page, "/questions");
    const card = cardOf(page, "durations-weeks");
    const stop = choiceButtons(card).last();
    await expect(stop).toHaveText("Stop this task");
    await expect(stop).toHaveClass(/danger/);
    await expect(choiceButtons(card).first()).not.toHaveClass(/danger/);
    const looks = await choiceButtons(card).evaluateAll((all) =>
      all.map((el) => {
        const { color, borderTopColor, backgroundColor } = getComputedStyle(el);
        return { color, borderTopColor, backgroundColor };
      }),
    );
    const [first, ...rest] = looks;
    const last = rest.pop();
    expect(last?.color).not.toBe(first?.color);
    expect(last?.borderTopColor).toBe(last?.color);
    expect(last?.backgroundColor).toBe(first?.backgroundColor);
    expect(rest.every((look) => look.color === first?.color)).toBe(true);
    await tall(stop);
    await onePerRow(card);
  });

  test("is not added to a question stored without it, and nothing there looks like it", async ({
    page,
  }) => {
    await signIn(page, "/questions");
    const old = cardOf(page, "config-loader");
    await expect(choiceButtons(old)).toHaveText(["First wins"]);
    await expect(old.locator(".danger")).toHaveCount(0);
    await expect(choiceButtons(cardOf(page, "iso-durations"))).toHaveCount(0);
  });
});

test.describe("a question that lists its options in its text", () => {
  test.beforeEach(async () => {
    await seedInlineQuestion();
  });

  test("shows each option as a button with its explanation, under a clamped lead @layout", async ({
    page,
  }, info) => {
    await page.clock.install();
    const sent = posts(page);
    await signIn(page, "/questions");
    await expect(cards(page)).toHaveCount(1);
    const card = cardOf(page, "lean-proof");

    const lead = card.locator(".prose .q-text");
    expect(await lead.innerText()).toMatch(/^I compiled the file .* Options:$/);
    if (info.project.name === "w375") {
      await expect(card.getByRole("button", { name: /^Show all/ })).toBeVisible();
      await expect(lead).toHaveClass(/clamp/);
    }

    await expect(choiceButtons(card)).toHaveCount(4);
    await expect(choiceButtons(card).last()).toHaveText("Stop this task");
    const labels = (await choiceButtons(card).allInnerTexts()).slice(0, 3);
    expect(labels.map((label) => label.slice(0, 3))).toEqual(["(a)", "(b)", "(c)"]);
    const notes = card.locator(".choices .note");
    await expect(notes).toHaveText([
      "I would keep looking for a proof and report back if I find none within the budget.",
      "I would prove that one instead, and the file's statement would change.",
      "I would adapt it and compile it here.",
    ]);
    for (const [at, label] of labels.entries()) {
      expect(label.length).toBeLessThanOrEqual(80);
      const note = notes.nth(at);
      await expect(note).toBeVisible();
      await expect(note.locator("xpath=ancestor-or-self::*[contains(@class,'clamp')]")).toHaveCount(
        0,
      );
      const button = choiceButtons(card).nth(at);
      await expect(button).toHaveAttribute(
        "aria-describedby",
        (await note.getAttribute("id")) ?? "",
      );
      const buttonBox = await button.boundingBox();
      const noteBox = await note.boundingBox();
      expect(noteBox?.y ?? 0).toBeGreaterThanOrEqual(
        (buttonBox?.y ?? 0) + (buttonBox?.height ?? 0),
      );
    }
    for (const button of await choiceButtons(card).all()) await tall(button);
    await onePerRow(card);
    expect((await overflow(page, "article.question")).page).toBeLessThanOrEqual(0);
    await inBoth(page, info, "question-choices-inline");
    await cardShots(page, card, info, "question-choices-inline-card");

    await choiceButtons(card).nth(2).click();
    await expect(field(card)).toHaveValue(labels[2] ?? "");
    await expect(send(card)).toBeFocused();
    await quiesce(page);
    expect(sent).toHaveLength(0);

    await send(card).click();
    await expect(sentBlock(card)).toBeVisible();
    expect(sent).toHaveLength(1);
    expect(JSON.parse(sent[0]?.postData() ?? "{}")).toEqual({
      answer: labels[2],
      expected_version: 0,
    });
  });
});
