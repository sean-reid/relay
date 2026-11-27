import { expect, test } from "@playwright/test";
import { IDS, longRun, PR_URL, scenario } from "../fixtures.ts";
import { seed } from "./backend.ts";
import { expectAccessible, quiesce, shot, signIn } from "./helpers.ts";

test.beforeEach(async () => {
  await seed(scenario());
});

test("run detail shows the header, state, tasks, candidate, and history", async ({
  page,
}, info) => {
  await signIn(page, `/runs/${IDS.publishing}`);
  await expect(page.getByRole("heading", { name: "iso-durations", level: 1 })).toBeVisible();
  await expect(page.locator(".sub.mono")).toContainText("c6bbaccc");
  await expect(page.locator(".sub.mono")).toContainText("sean-reid/relay-demo@ab4e3bc0");
  await expect(page.locator(".sub.mono")).toContainText("main");

  const state = page.getByRole("region", { name: "State" });
  await expect(state).toContainText("ready to publish");
  await expect(state).toContainText("$1.00 run budget");
  await expect(page.getByRole("link", { name: "View pull request" })).toHaveCount(0);
  await expect(page.getByRole("button", { name: /open pull request/i })).toHaveCount(0);

  const task = page.locator("article", { hasText: "iso-duration" }).first();
  await expect(task).toContainText("accepted");
  await expect(task).toContainText("Attempt 1 · sonnet · medium");
  await expect(task).toContainText("5 turns · 3 requests · 40,792 in / 3,058 out");
  await expect(task).toContainText("$0.0792");
  await expect(task).toContainText("Checks: pytest passed, scope passed, hygiene passed");
  await expect(task).toContainText("3 of 3");
  await expect(page.locator("article", { hasText: "fixtures" })).toContainText("not started");
  await expect(page.locator("article", { hasText: "docs" })).toContainText("running");

  await expect(page.getByRole("heading", { name: "Candidate" })).toBeVisible();
  await expect(page.getByText("head 7d1e0c20")).toBeVisible();
  await expect(page.getByText("Combined checks: combined passed")).toBeVisible();

  const history = page.locator(".timeline li");
  await expect(history).toHaveCount(4);
  await expect(history.first()).toContainText("publishing");
  await expect(history.first()).toContainText("the combined candidate passed every check");
  await expect(history.last()).toContainText("queued");
  await shot(page, info, "run-detail");
  await expectAccessible(page);
});

test("a run with a pull request links to it", async ({ page }, info) => {
  await signIn(page, `/runs/${IDS.pullRequest}`);
  const link = page.getByRole("link", { name: "View pull request" });
  await expect(link).toHaveAttribute("href", PR_URL);
  await expect(link).toHaveAttribute("rel", "noopener noreferrer");
  await expect(page.getByRole("region", { name: "State" })).toContainText("pull request");
  await shot(page, info, "run-detail-pr");
});

test("a run with nothing started yet says so", async ({ page }, info) => {
  await signIn(page, `/runs/${IDS.question}`);
  await expect(page.getByRole("region", { name: "State" })).toContainText("question");
  await expect(page.getByText("No events yet.")).toHaveCount(0);
  await expect(page.locator(".timeline li")).toHaveCount(1);
  await shot(page, info, "run-detail-bare");
});

test("reloading a deep link keeps the screen", async ({ page }) => {
  await signIn(page, `/runs/${IDS.publishing}`);
  await page.reload();
  await expect(page.getByRole("heading", { name: "iso-durations", level: 1 })).toBeVisible();
  await expect(page).toHaveURL(new RegExp(`/runs/${IDS.publishing}$`));
  await page.goto("/budget");
  await expect(page.getByRole("heading", { name: "Budget", level: 1 })).toBeVisible();
});

test("an unknown run says it does not exist", async ({ page }, info) => {
  await signIn(page, `/runs/${IDS.unknown}`);
  await expect(page.getByRole("heading", { name: "Run not found" })).toBeVisible();
  await expect(page.getByRole("link", { name: "Back to runs" })).toBeVisible();
  await shot(page, info, "run-unknown");
});

test("a run with more than 200 events shows the newest first", async ({ page }) => {
  await seed([longRun(450)]);
  const pages: string[] = [];
  page.on("request", (request) => {
    const url = new URL(request.url());
    if (url.pathname.endsWith("/events")) pages.push(url.searchParams.get("after") ?? "");
  });
  await signIn(page, `/runs/${IDS.long}`);
  const history = page.locator(".timeline li");
  await expect(history).toHaveCount(450);
  await expect(history.first()).toContainText("event 450");
  await expect(history.last()).toContainText("event 1");
  expect(pages).toHaveLength(3);
  expect(pages[0]).toBe("");
});

test("a caught-up poll makes one events request and appends only what is new", async ({ page }) => {
  await seed([longRun(30)]);
  await page.clock.install();
  await signIn(page, `/runs/${IDS.long}`);
  const history = page.locator(".timeline li");
  await expect(history).toHaveCount(30);

  const afters: (string | null)[] = [];
  page.on("request", (request) => {
    const url = new URL(request.url());
    if (url.pathname.endsWith("/events")) afters.push(url.searchParams.get("after"));
  });
  const caughtUp = page.waitForResponse((r) => new URL(r.url()).pathname.endsWith("/events"));
  await page.clock.fastForward(16_000);
  const answer = (await (await caughtUp).json()) as { items: unknown[]; next: string };
  await quiesce(page);
  expect(afters).toHaveLength(1);
  expect(afters[0]).not.toBeNull();
  expect(answer.items).toEqual([]);
  expect(answer.next).toBe(afters[0]);
  await expect(history).toHaveCount(30);

  await seed([longRun(32)]);
  afters.length = 0;
  await page.clock.fastForward(16_000);
  await expect(history).toHaveCount(32);
  expect(afters).toHaveLength(1);
  await expect(history.first()).toContainText("event 32");
});
