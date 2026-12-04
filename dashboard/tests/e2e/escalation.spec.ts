import type { Page } from "@playwright/test";
import { seedEscalation, type Escalated, type Seeded } from "./backend.ts";
import { expect, expectAccessible, shot, signIn, test } from "./helpers.ts";

let ids: Seeded & Escalated;

test.beforeEach(async () => {
  ids = await seedEscalation();
});

function task(page: Page, name: string) {
  return page.locator("article", { has: page.getByRole("heading", { name }) });
}

async function expectNoSidewaysScroll(page: Page): Promise<void> {
  const wide = await page.evaluate(
    () => document.documentElement.scrollWidth > document.documentElement.clientWidth,
  );
  expect(wide).toBe(false);
}

test("a task accepted on the dearer policy shows the policy it ran under and the pool @layout", async ({
  page,
}, info) => {
  await signIn(page, `/runs/${ids.escalated}`);
  const state = page.getByRole("region", { name: "State" });
  await expect(state).toContainText("Gross ceiling $14.00, pool included");
  await expect(state.locator('[data-key="pool"]')).toHaveText(
    "Escalation pool $8.00: $1.75 committed, $6.25 free. Another escalation needs $4.00.",
  );

  const api = task(page, "api");
  await expect(api).toContainText("code · standard-code@1, escalated to top-code@1");
  await expect(api).toContainText("Attempt 1 · sonnet · medium");
  await expect(api).toContainText("Attempt 2 · escalated to top-code@1 · opus · high");
  await expect(task(page, "cli")).not.toContainText("escalated");
  await expect(task(page, "cli")).toContainText("standard-code@1");
  await expectNoSidewaysScroll(page);
  await shot(page, info, "escalation-run");
  await expectAccessible(page);

  await page.emulateMedia({ colorScheme: "dark" });
  await expect(api).toContainText("Attempt 2 · escalated to top-code@1");
  await shot(page, info, "escalation-run-dark");
  await expectAccessible(page);
  await page.emulateMedia({ colorScheme: "light" });
});

test("a run whose pool is spent shows it and the task that could not escalate @layout", async ({
  page,
}, info) => {
  await signIn(page, `/runs/${ids.poolSpent}`);
  await expect(page.locator('[data-key="pool"]')).toHaveText(
    "Escalation pool $6.00: $3.50 committed, $2.50 free. Another escalation needs $4.00.",
  );
  await expect(task(page, "api")).toContainText("standard-code@1, escalated to top-code@1");
  const cli = task(page, "cli");
  await expect(cli).toContainText("failed");
  await expect(cli).toContainText("the escalation pool is spent");
  await expect(cli).not.toContainText("escalated to");
  await expectNoSidewaysScroll(page);
  await shot(page, info, "escalation-pool-spent");
  await expectAccessible(page);
});

test("the runs list shows the ceiling with the pool in each run's card @layout", async ({
  page,
}, info) => {
  await signIn(page);
  const accepted = page.locator(`[data-key="run:${ids.escalated}"]`);
  await expect(accepted).toContainText("3 of 3 tasks accepted");
  await expect(accepted).toContainText("of $14.00");
  const stopped = page.locator(`[data-key="run:${ids.poolSpent}"]`);
  await expect(stopped).toContainText("of $12.00");
  await expectNoSidewaysScroll(page);
  await shot(page, info, "escalation-runs");
  await accepted.click();
  await expect(page).toHaveURL(new RegExp(`/runs/${ids.escalated}$`));
});

test("a decision for an escalated attempt says which policy it escalated from", async ({
  page,
}, info) => {
  await signIn(page, "/decisions");
  const second = page.locator(".decision", { hasText: "api · attempt 2" });
  const escalated = second.filter({ hasText: "Escalated from" });
  await expect(escalated).toHaveCount(2);
  await expect(escalated.first()).toContainText("top-code@1");
  await expect(escalated.first()).toContainText("standard-code@1");
  await expect(page.locator(".decision", { hasText: "api · attempt 1" }).first()).not.toContainText(
    "Escalated from",
  );
  await shot(page, info, "escalation-decisions");
});
