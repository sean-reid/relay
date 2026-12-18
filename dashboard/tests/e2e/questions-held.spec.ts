import { seedQuestions } from "./backend.ts";
import { expect, signIn, test } from "./helpers.ts";
import { accessible, cardOf, cards } from "./questions-parts.ts";

test.beforeEach(async () => {
  await seedQuestions();
});

const heldBlock = (card: ReturnType<typeof cardOf>) => card.locator("[data-key^='held:']");

test("a stuck question lists the failing held-out tests as text @layout", async ({
  page,
}, info) => {
  await signIn(page, "/questions");
  await expect(cards(page)).toHaveCount(4);
  const card = cardOf(page, "durations-parse");
  const block = heldBlock(card);
  await expect(block).toBeVisible();
  await expect(block).toContainText("Held-out check hidden-tests");
  await expect(block).toContainText("failed: test_reach_of_sink");
  await expect(block).toContainText("failed: <b>test_loop</b> stays text");
  await expect(block.locator("b")).toHaveCount(0);
  await card.scrollIntoViewIfNeeded();
  await card.screenshot({ path: `screenshots/${info.project.name}/question-held-out.png` });
  await accessible(page);
});

test("a question that is not stuck shows no held-out block @layout", async ({ page }) => {
  await signIn(page, "/questions");
  await expect(cards(page)).toHaveCount(4);
  for (const project of ["durations-weeks", "iso-durations", "config-loader"]) {
    await expect(cardOf(page, project)).toBeVisible();
    await expect(heldBlock(cardOf(page, project))).toBeHidden();
  }
});
