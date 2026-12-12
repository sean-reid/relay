import type { Page, Request, Route } from "@playwright/test";
import {
  publisherActs,
  publisherReleasesBranch,
  publisherTakesBranch,
  runMoved,
  runReverified,
  seedPublish,
  type Seeded,
} from "./backend.ts";
import {
  advanceUntil,
  expect,
  expectAccessible,
  advanceUntilRequest,
  injectApi,
  pollRun,
  quiesce,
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

test("the button shows for a run that is publishing and for no other @layout", async ({
  page,
}, info) => {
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

test("pressing Publish asks in place, and Cancel puts the button back @layout", async ({
  page,
}, info) => {
  const sent = posts(page);
  await signIn(page, `/runs/${ids.publishing}`);
  await publish(page).click();

  const group = confirmGroup(page);
  await expect(group).toBeVisible();
  await expect(group).toContainText("Open a pull request on OWNER/REPO?");
  await expect(publish(page)).toHaveCount(0);
  const confirm = group.getByRole("button", { name: "Confirm" });
  const cancel = group.getByRole("button", { name: "Cancel" });
  await expect(page.locator("[data-key='confirm-text']")).toBeFocused();
  for (const control of [confirm, cancel]) {
    await expect
      .poll(async () => (await control.boundingBox())?.height ?? 0)
      .toBeGreaterThanOrEqual(44);
  }
  await shot(page, info, "publish-2-confirm");
  await expectAccessible(page);

  await page.keyboard.press("Tab");
  await expect(confirm).toBeFocused();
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

test("a failed attempt shows its problem, and Try again asks once more @layout", async ({
  page,
}, info) => {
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
  await expect
    .poll(async () => (await retry.boundingBox())?.height ?? 0)
    .toBeGreaterThanOrEqual(44);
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

const CORS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Headers": "authorization, content-type",
};

async function tabTo(page: Page, key: string): Promise<void> {
  for (let presses = 0; presses < 60; presses += 1) {
    const at = await page.evaluate(() => document.activeElement?.getAttribute("data-key") ?? "");
    if (at === key) return;
    await page.keyboard.press("Tab");
  }
  throw new Error(`Tab never reached ${key}`);
}

async function ask(page: Page): Promise<void> {
  await publish(page).click();
  await confirmGroup(page).getByRole("button", { name: "Confirm" }).click();
  await expect(requested(page)).toBeVisible();
}

test("holding Enter on Publish opens the prompt and confirms nothing", async ({ page }) => {
  const sent = posts(page);
  await signIn(page, `/runs/${ids.publishing}`);
  await publish(page).focus();
  await page.keyboard.down("Enter");
  for (let repeat = 0; repeat < 5; repeat += 1) await page.keyboard.down("Enter");
  await page.keyboard.up("Enter");
  await expect(confirmGroup(page)).toBeVisible();
  await expect(page.locator("[data-key='confirm-text']")).toBeFocused();
  await quiesce(page);
  expect(sent).toHaveLength(0);
});

test("the keyboard alone publishes: Publish, then Confirm", async ({ page }) => {
  const sent = posts(page);
  await signIn(page, `/runs/${ids.publishing}`);
  await tabTo(page, "publish");
  await page.keyboard.press("Enter");
  await expect(page.locator("[data-key='confirm-text']")).toBeFocused();
  await page.keyboard.press("Tab");
  await expect(page.getByRole("button", { name: "Confirm" })).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(requested(page)).toBeFocused();
  expect(sent).toHaveLength(1);
});

test("the keyboard alone retries a failed attempt", async ({ page }) => {
  await page.clock.install();
  const sent = posts(page);
  await publisherTakesBranch(ids.publishing);
  await signIn(page, `/runs/${ids.publishing}`);
  await ask(page);
  expect((await publisherActs()).failed).toBe(true);
  await advanceUntil(
    page,
    async () => (await page.locator("[data-key='publish-problem']").count()) === 1,
  );
  await publisherReleasesBranch(ids.publishing);
  await tabTo(page, "retry");
  await page.keyboard.press("Enter");
  await expect(requested(page)).toBeFocused();
  expect(sent).toHaveLength(2);
});

test("a double click on Confirm sends one request", async ({ page }) => {
  const sent = posts(page);
  await signIn(page, `/runs/${ids.publishing}`);
  await publish(page).click();
  await confirmGroup(page).getByRole("button", { name: "Confirm" }).dblclick();
  await expect(requested(page)).toBeVisible();
  await quiesce(page);
  expect(sent).toHaveLength(1);
});

test("a long unbroken problem stays inside the card at 375 @layout", async ({ page }) => {
  const long = `relay${"x".repeat(180)}`;
  await signIn(page, `/runs/${ids.publishing}`);
  const detail = await page.evaluate(async (id) => {
    const response = await fetch(`/config.json`);
    return { id, config: (await response.json()) as { apiUrl: string } };
  }, ids.publishing);
  const pattern = `${detail.config.apiUrl}/runs/${ids.publishing}`;
  await page.route(pattern, async (route: Route) => {
    if (route.request().method() === "OPTIONS") {
      await route.fulfill({ status: 204, headers: CORS });
      return;
    }
    const real = await route.fetch();
    const body = (await real.json()) as { run: { version: number } };
    const request = {
      schema_version: "1.0",
      run_id: ids.publishing,
      requested_by: { kind: "owner", id: "o" },
      requested_at: "2026-11-27T09:00:00Z",
      run_version: body.run.version,
      problem: long,
      attempted_at: "2026-11-27T09:01:00Z",
    };
    await route.fulfill({
      response: real,
      headers: { ...real.headers(), ...CORS },
      json: { ...body, publish_request: request },
    });
  });
  await page.reload();
  const problem = page.locator("[data-key='publish-problem']");
  await expect(problem).toContainText(long);
  const sizes = await page.evaluate(() => ({
    page: document.documentElement.scrollWidth - document.documentElement.clientWidth,
    card: (() => {
      const el = document.querySelector<HTMLElement>("[data-key='publish-problem']");
      return el ? el.scrollWidth - el.clientWidth : -1;
    })(),
  }));
  expect(sizes.page).toBeLessThanOrEqual(0);
  expect(sizes.card).toBeLessThanOrEqual(0);
});

test("a poll that began before the request finished cannot undo its answer", async ({ page }) => {
  await page.clock.install();
  await signIn(page, `/runs/${ids.publishing}`);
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
  await page.route(`${config.apiUrl}/runs/${ids.publishing}`, async (route: Route) => {
    if (!armed || delayed || route.request().method() !== "GET") {
      await route.continue();
      return;
    }
    delayed = true;
    const real = await route.fetch();
    await held;
    await route.fulfill({ response: real, headers: { ...real.headers(), ...CORS } });
  });
  armed = true;
  await advanceUntilRequest(page, (url) => url.pathname === `/runs/${ids.publishing}`);
  await expect.poll(() => delayed).toBe(true);

  await ask(page);
  release();
  await quiesce(page);
  await expect(requested(page)).toBeVisible();
  await expect(publish(page)).toHaveCount(0);
});

test("a 503 with Retry-After shows the notice, and Try again reopens the prompt", async ({
  page,
}) => {
  let calls = 0;
  await injectApi(
    page,
    "**/runs/*/publish",
    503,
    {
      error: { code: "store_unavailable", message: "The store did not answer in time; try again." },
    },
    { "Retry-After": "7" },
    () => {
      calls += 1;
    },
  );
  await signIn(page, `/runs/${ids.publishing}`);
  await publish(page).click();
  await confirmGroup(page).getByRole("button", { name: "Confirm" }).click();
  await expect(page.getByRole("heading", { name: "The API had an error" })).toBeVisible();
  await expect(
    page.locator(".notice").getByText("The store did not answer in time; try again."),
  ).toBeVisible();
  await expect(page.locator("[data-key='publish-error']")).toBeFocused();
  await expect(page.locator(".sr-only")).toContainText("The publish request failed.");
  await expectAccessible(page);

  await page.getByRole("button", { name: "Try again" }).click();
  await expect(confirmGroup(page)).toBeVisible();
  await expect(page.getByRole("heading", { name: "The API had an error" })).toHaveCount(0);
  expect(calls).toBe(1);
  await confirmGroup(page).getByRole("button", { name: "Confirm" }).click();
  await expect.poll(() => calls).toBe(2);
});

test("a failed publish request's notice stays through a good poll @layout", async ({
  page,
}, info) => {
  await injectApi(page, "**/runs/*/publish", 503, {
    error: { code: "store_unavailable", message: "The store did not answer in time; try again." },
  });
  await signIn(page, `/runs/${ids.publishing}`);
  await publish(page).click();
  await confirmGroup(page).getByRole("button", { name: "Confirm" }).click();
  const heading = page.getByRole("heading", { name: "The API had an error" });
  await expect(heading).toBeVisible();

  await pollRun(page, ids.publishing);
  await expect(heading).toBeVisible();
  await expect(page.locator("[data-key='publish-error']")).toBeFocused();
  await shot(page, info, "publish-notice-after-poll");
});

test("a conflict that is not about the run moving shows the error notice", async ({ page }) => {
  await injectApi(page, "**/runs/*/publish", 409, {
    error: { code: "idempotency_conflict", message: "That key queued a run with other contents." },
  });
  await signIn(page, `/runs/${ids.publishing}`);
  await publish(page).click();
  await confirmGroup(page).getByRole("button", { name: "Confirm" }).click();
  await expect(page.getByRole("heading", { name: "That run changed" })).toBeVisible();
  await expect(
    page.locator(".notice").getByText("That key queued a run with other contents."),
  ).toBeVisible();
});

test.describe("dark", () => {
  test.use({ colorScheme: "dark" });

  test("the four states pass axe in dark", async ({ page }, info) => {
    await page.clock.install();
    await publisherTakesBranch(ids.publishing);
    await signIn(page, `/runs/${ids.publishing}`);
    await expect(publish(page)).toBeVisible();
    await shot(page, info, "publish-1-button-dark");
    await expectAccessible(page);

    await publish(page).click();
    await expect(confirmGroup(page)).toBeVisible();
    await shot(page, info, "publish-2-confirm-dark");
    await expectAccessible(page);

    await confirmGroup(page).getByRole("button", { name: "Confirm" }).click();
    await expect(requested(page)).toBeVisible();
    await shot(page, info, "publish-3-pending-dark");
    await expectAccessible(page);

    expect((await publisherActs()).failed).toBe(true);
    await advanceUntil(
      page,
      async () => (await page.locator("[data-key='publish-problem']").count()) === 1,
    );
    await shot(page, info, "publish-4-failed-dark");
    await expectAccessible(page);
  });
});

test("a key already held does not click Confirm again", async ({ page }) => {
  const sent = posts(page);
  await signIn(page, `/runs/${ids.publishing}`);
  await publish(page).focus();
  await page.keyboard.down("Enter");
  await expect(page.locator("[data-key='confirm-text']")).toBeFocused();
  await page.keyboard.press("Tab");
  await expect(page.getByRole("button", { name: "Confirm" })).toBeFocused();
  await page.keyboard.down("Enter");
  await page.keyboard.down("Enter");
  await page.keyboard.up("Enter");
  await quiesce(page);
  expect(sent).toHaveLength(0);
  await expect(confirmGroup(page)).toBeVisible();
});

test("focus is not dropped when the error notice goes away as the view changes", async ({
  page,
}) => {
  await page.clock.install();
  await injectApi(page, "**/runs/*/publish", 503, {
    error: { code: "store_unavailable", message: "The store did not answer in time; try again." },
  });
  await signIn(page, `/runs/${ids.publishing}`);
  await publish(page).click();
  await confirmGroup(page).getByRole("button", { name: "Confirm" }).click();
  await expect(page.locator("[data-key='publish-error']")).toBeFocused();
  await runMoved(ids.publishing, "paused");
  await advanceUntil(page, async () => (await page.locator(".notice").count()) === 0);
  await expect(page.locator("[data-key='state']")).toBeFocused();
});

test("focus goes to the State card when a quiet reload leaves nothing to press", async ({
  page,
}) => {
  await signIn(page, `/runs/${ids.publishing}`);
  await publish(page).click();
  await page.keyboard.press("Tab");
  const confirm = page.getByRole("button", { name: "Confirm" });
  await expect(confirm).toBeFocused();
  await runMoved(ids.publishing, "paused");
  await page.keyboard.press("Enter");
  await expect(page.getByRole("region", { name: "State" })).toContainText("paused");
  await expect(publish(page)).toHaveCount(0);
  await expect(page.locator(".banner")).toHaveCount(0);
  await expect(page.locator("[data-key='state']")).toBeFocused();
});

test("focus follows the panel when a poll changes its state under it", async ({ page }) => {
  await page.clock.install();
  await signIn(page, `/runs/${ids.publishing}`);
  await publish(page).click();
  await confirmGroup(page).getByRole("button", { name: "Confirm" }).click();
  await expect(requested(page)).toBeFocused();
  await publisherTakesBranch(ids.publishing);
  expect((await publisherActs()).failed).toBe(true);
  await advanceUntil(
    page,
    async () => (await page.locator("[data-key='publish-problem']").count()) === 1,
  );
  await expect(page.getByRole("button", { name: "Try again" })).toBeFocused();
});
