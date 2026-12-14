import type { Locator, Page } from "@playwright/test";
import { seedHints } from "./backend.ts";
import { expect, injectApi, pollRun, shot, signIn, test } from "./helpers.ts";
import { accessible, overflow, tall } from "./questions-parts.ts";

const FIRST = "the bug is in the lexer, not the parser";
const SECOND = "the lemma you need is in Mathlib as Nat.add_comm";
const NOTE = "A running attempt does not see it. The hint goes into the task's next attempt, once.";
let run: string;

test.beforeEach(async () => {
  run = await seedHints();
});

const hints = (page: Page, task: string): Locator =>
  page.getByRole("region", { name: `Hints for ${task}` });
const box = (page: Page, task: string): Locator => page.getByLabel(`Tell ${task} something`);
const send = (page: Page, task: string): Locator =>
  hints(page, task).getByRole("button", { name: /^Send/ });

test("a task lists each hint and whether an attempt took it @layout", async ({ page }, info) => {
  await signIn(page, `/runs/${run}`);
  const api = hints(page, "api");
  await expect(api).toContainText(FIRST);
  await expect(api).toContainText(/Delivered to attempt 1 .*ago|Delivered to attempt 1 just now/);
  await expect(api).toContainText(SECOND);
  await expect(api).toContainText("Not delivered yet. It goes into the next attempt.");
  await expect(api).toContainText(NOTE);
  await expect(api).toContainText("owner");

  await expect(box(page, "guide")).toBeVisible();
  await expect(hints(page, "guide")).not.toContainText("Delivered");
  await expect(hints(page, "cli")).toHaveCount(0);
  await expect(page.getByLabel("Tell cli something")).toHaveCount(0);

  await tall(send(page, "api"));
  await tall(box(page, "api"));
  const sizes = await overflow(page, ".detail");
  expect(sizes.page).toBeLessThanOrEqual(0);
  expect(sizes.box).toBeLessThanOrEqual(0);
  await api.scrollIntoViewIfNeeded();
  await shot(page, info, "hints-listed");
  await accessible(page);
});

test("the box gives the task a hint, which is listed as waiting and survives a reload @layout", async ({
  page,
}, info) => {
  await signIn(page, `/runs/${run}`);
  await expect(send(page, "guide")).toBeDisabled();
  await box(page, "guide").fill("keep the guide under two pages");
  await expect(send(page, "guide")).toBeEnabled();
  await send(page, "guide").click();

  const guide = hints(page, "guide");
  await expect(guide).toContainText("keep the guide under two pages");
  await expect(guide).toContainText("Not delivered yet. It goes into the next attempt.");
  await expect(box(page, "guide")).toHaveValue("");
  await expect(send(page, "guide")).toBeDisabled();
  await expect(page.locator("[aria-live='polite']").first()).toContainText(
    "The hint was sent to guide. Its next attempt starts with it.",
  );
  await guide.scrollIntoViewIfNeeded();
  await shot(page, info, "hints-sent");

  await page.reload();
  await expect(hints(page, "guide")).toContainText("keep the guide under two pages");
  await expect(hints(page, "api")).toContainText(FIRST);
});

test("text typed in the box stays through a poll", async ({ page }) => {
  await page.clock.install();
  await signIn(page, `/runs/${run}`);
  await box(page, "guide").fill("half a thought");
  await box(page, "guide").focus();
  await pollRun(page, run);
  await expect(box(page, "guide")).toHaveValue("half a thought");
  await expect(box(page, "guide")).toBeFocused();
});

test("a hint over 1,000 characters cannot be sent and the count says by how much @layout", async ({
  page,
}) => {
  await signIn(page, `/runs/${run}`);
  await box(page, "guide").fill("x".repeat(1003));
  await expect(send(page, "guide")).toBeDisabled();
  await expect(hints(page, "guide")).toContainText("1,003 of 1,000, 3 too many");
  await expect(box(page, "guide")).toHaveAttribute("aria-invalid", "true");
  await box(page, "guide").fill("x".repeat(1000));
  await expect(send(page, "guide")).toBeEnabled();
});

test("a hint that looks like a credential is refused beside the box and kept for editing", async ({
  page,
}, info) => {
  await signIn(page, `/runs/${run}`);
  await box(page, "guide").fill("use ghp_" + "a1b2c3d4e5f6".repeat(3) + " to log in");
  await send(page, "guide").click();
  const refusal = page.locator("[data-key='hint-error:guide']");
  await expect(refusal).toContainText("looks like a credential");
  await expect(refusal).toHaveAttribute("role", "alert");
  await expect(box(page, "guide")).not.toHaveValue("");
  await expect(hints(page, "guide")).not.toContainText("Not delivered yet. It goes");
  await refusal.scrollIntoViewIfNeeded();
  await shot(page, info, "hints-refused");
  await box(page, "guide").fill("say where the key is kept");
  await expect(refusal).toHaveCount(0);
});

test("a task that finished before the hint arrives is refused with the reason", async ({
  page,
}) => {
  await signIn(page, `/runs/${run}`);
  await box(page, "guide").fill("one more thing");
  await injectApi(page, "**/runs/*/tasks/*/hints", 409, {
    error: {
      code: "task_not_running",
      message: "Task guide is accepted, so it takes no more work and a hint would reach nothing.",
    },
  });
  await send(page, "guide").click();
  await expect(page.locator("[data-key='hint-error:guide']")).toContainText("is accepted");
});
