import type { Page, Request } from "@playwright/test";
import {
  publisherActs,
  publisherReleasesBranch,
  publisherTakesBranch,
  runReverified,
  seedPublish,
  type Seeded,
} from "./backend.ts";
import {
  advanceUntil,
  expect,
  expectAccessible,
  injectApi,
  shot,
  signIn,
  test,
} from "./helpers.ts";

let ids: Seeded;

test.beforeEach(async () => {
  ids = await seedPublish();
});

const publish = (page: Page) => page.getByRole("button", { name: "Publish", exact: true });
const confirmGroup = (page: Page) =>
  page.getByRole("group", { name: "Open a pull request on OWNER/REPO?" });
const requested = (page: Page) => page.locator("[data-key='publish-status']");

function posts(page: Page): Request[] {
  const seen: Request[] = [];
  page.on("request", (request) => {
    if (request.method() === "POST" && request.url().endsWith("/publish")) seen.push(request);
  });
  return seen;
}

test("the button shows for a run that is publishing and for no other", async ({ page }, info) => {
  await signIn(page, `/runs/${ids.publishing}`);
  const button = publish(page);
  await expect(button).toBeVisible();
  const box = await button.boundingBox();
  expect(box?.height ?? 0).toBeGreaterThanOrEqual(44);
  await expect(
    page.getByText(/pushes relay\/run-[0-9a-f]{8} and opens a pull request/i),
  ).toBeVisible();
  await shot(page, info, "publish-1-button");
  await expectAccessible(page);

  for (const other of [ids.running, ids.question, ids.failed, ids.cancelled, ids.pullRequest]) {
    await page.goto(`/runs/${other}`);
    await expect(page.getByRole("region", { name: "State" })).toBeVisible();
    await expect(publish(page)).toHaveCount(0);
    await expect(requested(page)).toHaveCount(0);
  }
});

test("pressing Publish asks in place, and Cancel puts the button back", async ({ page }, info) => {
  const sent = posts(page);
  await signIn(page, `/runs/${ids.publishing}`);
  await publish(page).click();

  const group = confirmGroup(page);
  await expect(group).toBeVisible();
  await expect(group).toContainText("Open a pull request on OWNER/REPO?");
  await expect(publish(page)).toHaveCount(0);
  const confirm = group.getByRole("button", { name: "Confirm" });
  const cancel = group.getByRole("button", { name: "Cancel" });
  await expect(confirm).toBeFocused();
  for (const control of [confirm, cancel]) {
    expect((await control.boundingBox())?.height ?? 0).toBeGreaterThanOrEqual(44);
  }
  await shot(page, info, "publish-2-confirm");
  await expectAccessible(page);

  await page.keyboard.press("Tab");
  await expect(cancel).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(confirmGroup(page)).toHaveCount(0);
  await expect(publish(page)).toBeFocused();
  expect(sent).toHaveLength(0);
});

test("confirming records the request, and the pull request link appears once it is open", async ({
  page,
}, info) => {
  await page.clock.install();
  const sent = posts(page);
  await signIn(page, `/runs/${ids.publishing}`);
  await publish(page).click();
  await confirmGroup(page).getByRole("button", { name: "Confirm" }).click();

  await expect(requested(page)).toBeVisible();
  await expect(publish(page)).toHaveCount(0);
  await expect(confirmGroup(page)).toHaveCount(0);
  await expect(page.locator(".sr-only")).toHaveText("Publishing requested.");
  await expect(page.getByRole("link", { name: "View pull request" })).toHaveCount(0);
  expect(sent).toHaveLength(1);
  const answer = (await (await sent[0]?.response())?.json()) as {
    run: { version: number };
    publish_request: { run_version: number };
  };
  expect(JSON.parse(sent[0]?.postData() ?? "{}")).toEqual({ expected_version: answer.run.version });
  expect(answer.publish_request.run_version).toBe(answer.run.version);
  await shot(page, info, "publish-3-pending");
  await expectAccessible(page);

  await page.reload();
  await expect(requested(page)).toBeVisible();
  await expect(publish(page)).toHaveCount(0);

  const pass = await publisherActs();
  expect(pass.failed).toBe(false);
  expect(pass.lines).toHaveLength(1);
  expect(pass.lines[0]).toContain(ids.publishing);

  await advanceUntil(
    page,
    async () => (await page.getByRole("link", { name: "View pull request" }).count()) === 1,
  );
  const link = page.getByRole("link", { name: "View pull request" });
  await expect(link).toHaveAttribute("href", /^https:\/\/github\.test\/OWNER\/REPO\/pull\/\d+$/);
  await expect(page.getByRole("region", { name: "State" })).toContainText("pull request");
  await expect(requested(page)).toHaveCount(0);
  await expect(page.locator(".sr-only")).toHaveText("The pull request is open.");
  await expect(page.locator(".timeline li").first()).toContainText("completed with pr");
  await expect(page.locator(".timeline li").first()).toContainText(
    "the owner requested it from the dashboard",
  );
});

test("a failed attempt shows its problem, and Try again asks once more", async ({ page }, info) => {
  await page.clock.install();
  const sent = posts(page);
  await publisherTakesBranch(ids.publishing);
  await signIn(page, `/runs/${ids.publishing}`);
  await publish(page).click();
  await confirmGroup(page).getByRole("button", { name: "Confirm" }).click();
  await expect(requested(page)).toBeVisible();

  const pass = await publisherActs();
  expect(pass.failed).toBe(true);
  await advanceUntil(
    page,
    async () => (await page.locator("[data-key='publish-problem']").count()) === 1,
  );
  const problem = page.locator("[data-key='publish-problem']");
  await expect(problem).toContainText(/already has relay\/run-[0-9a-f]{8}/);
  await expect(requested(page)).toHaveCount(0);
  await expect(publish(page)).toHaveCount(0);
  await expect(page.locator(".sr-only")).toContainText("Publishing failed.");
  const retry = page.getByRole("button", { name: "Try again" });
  expect((await retry.boundingBox())?.height ?? 0).toBeGreaterThanOrEqual(44);
  await shot(page, info, "publish-4-failed");
  await expectAccessible(page);

  await publisherReleasesBranch(ids.publishing);
  await retry.click();
  await expect(requested(page)).toBeVisible();
  await expect(problem).toHaveCount(0);
  expect(sent).toHaveLength(2);

  expect((await publisherActs()).failed).toBe(false);
  await advanceUntil(
    page,
    async () => (await page.getByRole("link", { name: "View pull request" }).count()) === 1,
  );
});

test("a run that moved since the page read it reloads without an error", async ({ page }) => {
  await signIn(page, `/runs/${ids.publishing}`);
  await expect(publish(page)).toBeVisible();
  await runReverified(ids.publishing);

  const answers: number[] = [];
  page.on("response", (response) => {
    if (response.request().method() === "POST") answers.push(response.status());
  });
  await publish(page).click();
  await confirmGroup(page).getByRole("button", { name: "Confirm" }).click();
  await expect.poll(() => answers).toEqual([409]);

  await expect(confirmGroup(page)).toHaveCount(0);
  await expect(page.locator(".banner")).toHaveCount(0);
  await expect(page.locator(".notice")).toHaveCount(0);
  await expect(page.locator("[role='alert']")).toHaveCount(0);
  await expect(requested(page)).toHaveCount(0);
  await expect(publish(page)).toBeVisible();

  await publish(page).click();
  await confirmGroup(page).getByRole("button", { name: "Confirm" }).click();
  await expect(requested(page)).toBeVisible();
  expect(answers).toEqual([409, 202]);
});

test("another failure uses the error notice and Try again sends the request again", async ({
  page,
}) => {
  let calls = 0;
  await injectApi(
    page,
    "**/runs/*/publish",
    500,
    { error: { code: "internal_error", message: "The API failed unexpectedly." } },
    {},
    () => {
      calls += 1;
    },
  );
  await signIn(page, `/runs/${ids.publishing}`);
  await publish(page).click();
  await confirmGroup(page).getByRole("button", { name: "Confirm" }).click();
  await expect(page.getByRole("heading", { name: "The API had an error" })).toBeVisible();
  await expect(page.getByText("The API failed unexpectedly.")).toBeVisible();
  await expect(requested(page)).toHaveCount(0);
  await page.getByRole("button", { name: "Try again" }).click();
  await expect.poll(() => calls).toBe(2);
});
