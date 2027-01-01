import {
  extendLong,
  seedCheckOutput,
  seedDamagedManifest,
  seedDamagedRun,
  seedDefault,
  seedEmpty,
  seedGaveUp,
  seedLive,
  seedLong,
  seedLongLarge,
  type Seeded,
} from "./backend.ts";
import {
  advanceUntil,
  advanceUntilRequest,
  expect,
  expectAccessible,
  openDetails,
  pollRun,
  quiesce,
  shot,
  signIn,
  test,
} from "./helpers.ts";

const PULL_REQUEST = "https://github.com/sean-reid/relay-demo/pull/12";
let ids: Seeded;

test.beforeEach(async () => {
  ids = await seedDefault();
});

test("run detail shows the header, state, tasks, candidate, and history", async ({
  page,
}, info) => {
  await signIn(page, `/runs/${ids.publishing}`);
  await expect(page.getByRole("heading", { name: "iso-durations", level: 1 })).toBeVisible();
  const sub = page.locator(".sub.mono");
  await expect(sub).toHaveText("OWNER/REPO → main");

  const state = page.getByRole("region", { name: "State" });
  await expect(state).toContainText("ready to publish");
  await expect(state.locator('[data-key="say-state"]')).toHaveText(
    "The work is done and waits for you to publish it.",
  );
  await expect(state.locator('[data-key="say-spent"]')).toHaveText(
    /^Spent \$\d+\.\d{2} of the \$6\.00 budget so far\.$/,
  );
  await expect(state.locator('[data-key="say-now"]')).toHaveText(
    "Nothing is being worked on right now.",
  );
  await expect(state.locator('[data-key="say-passed"]')).toHaveText(
    "3 of 3 tasks accepted (api, cli and guide), and the combined change passed its checks.",
  );
  await expect(state.locator('[data-key="say-rest"]')).toHaveText("Nothing is waiting or failed.");
  await expect(page.getByRole("link", { name: "View pull request" })).toHaveCount(0);
  await expect(page.getByRole("button", { name: /open pull request/i })).toHaveCount(0);

  const api = page.locator("article", { has: page.getByRole("heading", { name: "api" }) });
  await expect(api).toContainText("accepted");
  await expect(api.locator("p.m", { hasText: "1 of 1 check passed." })).toBeVisible();
  await expect(api.getByText("code · standard-code@1")).toBeHidden();
  await openDetails(page, "api");
  await expect(api.getByText("code · standard-code@1")).toBeVisible();
  await expect(api).toContainText("Attempt 1 · sonnet · medium");
  await expect(api).toContainText("5 turns · 3 requests · 40,792 in / 3,058 out");
  await expect(api).toContainText("$0.0792");
  await expect(api).toContainText("Checks: api-has-reach passed");

  const cli = page.locator("article", { has: page.getByRole("heading", { name: "cli" }) });
  await expect(cli).toContainText("accepted");
  await expect(cli).toContainText("Attempt 1");
  await expect(cli).not.toContainText("turns");

  const guide = page.locator("article", { has: page.getByRole("heading", { name: "guide" }) });
  await expect(guide).toContainText("documentation · grounded-writing@1 · after api, cli");

  await openDetails(page, "run");
  await expect(page.locator('[data-key="run-source"]')).toContainText(
    `Run ${ids.publishing.slice(0, 8)} · source `,
  );
  await expect(page.getByRole("heading", { name: "Combined change" })).toBeVisible();
  await expect(page.getByText(/^latest commit [0-9a-f]{8}$/)).toBeVisible();
  await expect(page.getByText(/Combined checks: api-has-reach passed/)).toBeVisible();

  const history = page.locator(".timeline li");
  await expect(history.first()).toContainText("publishing");
  await expect(history.last()).toContainText("queued");
  await expect(history.last()).toContainText("the owner submitted this exact revision");
  await expect(history.last()).toContainText("owner");
  expect(await history.count()).toBeGreaterThan(8);
  await expect(page).toHaveTitle("iso-durations - relay");
  await shot(page, info, "run-detail");
  await expectAccessible(page);
});

test("a run with a pull request links to it @layout", async ({ page }, info) => {
  await signIn(page, `/runs/${ids.pullRequest}`);
  const link = page.getByRole("link", { name: "View pull request" });
  await expect(link).toHaveAttribute("href", PULL_REQUEST);
  await expect(link).toHaveAttribute("rel", "noopener noreferrer");
  await expect(page.getByRole("region", { name: "State" })).toContainText("pull request");
  await shot(page, info, "run-detail-pr");
});

test("a run waiting on the owner shows its blocked task @layout", async ({ page }, info) => {
  await signIn(page, `/runs/${ids.question}`);
  await expect(page.getByRole("region", { name: "State" })).toContainText("question");
  const api = page.locator("article", { has: page.getByRole("heading", { name: "api" }) });
  await expect(api).toContainText("blocked");
  await expect(api).toContainText("Blocked:");
  await expect(page.locator('[data-key="say-state"]')).toHaveText(
    "This run is waiting for your answer.",
  );
  await expect(page.locator(".timeline li").first()).toContainText("needs input");
  const state = page.getByRole("region", { name: "State" });
  const answer = state.getByRole("link", { name: "Answer 1 question" });
  expect((await answer.boundingBox())?.height ?? 0).toBeGreaterThanOrEqual(44);
  await shot(page, info, "run-detail-question");
  await expectAccessible(page);
  await answer.click();
  await expect(page).toHaveURL(new RegExp(`/questions#question-${ids.question}-api-1-1$`));
  await expect(page.locator(`[id='question-${ids.question}-api-1-1']`)).toBeFocused();
});

test("a run that gave up says what happened in its state card @layout", async ({ page }, info) => {
  const { gaveUp } = await seedGaveUp();
  await signIn(page, `/runs/${gaveUp}`);
  const state = page.getByRole("region", { name: "State" });
  await expect(state).toContainText("incomplete");
  await expect(state.locator('[data-key="happened"]')).toHaveText(
    /^What happened: [a-z0-9-]+ failed in task api: \S/,
  );
  await expect(state.locator('[data-key="say-state"]')).toHaveText(
    "This run ended with work left undone, and nothing more happens on its own.",
  );
  await expect(state.getByRole("link", { name: /^Answer/ })).toHaveCount(0);
  await shot(page, info, "run-detail-failed");
  await expectAccessible(page);
});

test("a rejected attempt shows what its failed checks wrote @layout", async ({ page }, info) => {
  const { checked } = await seedCheckOutput();
  const asked: string[] = [];
  page.on("request", (request) => {
    const { pathname } = new URL(request.url());
    if (request.method() === "GET" && pathname.endsWith("/log")) asked.push(pathname);
  });
  await page.clock.install();
  await signIn(page, `/runs/${checked}`);
  const api = page.locator("article", { has: page.getByRole("heading", { name: "api" }) });
  const show = (check: string) =>
    api.getByRole("button", { name: `Show output of ${check}, attempt 1 of api` });
  await expect(show("api-report")).toBeVisible();
  await expect(api.getByRole("button", { name: /^Show output/ })).toHaveCount(2);
  await expect(api.getByRole("button", { name: /^Copy the command/ })).toBeVisible();
  expect((await show("api-report").boundingBox())?.height ?? 0).toBeGreaterThanOrEqual(44);
  expect(asked).toEqual([]);

  await show("api-has-reach").click();
  await expect(api).toContainText("This check wrote no output.");

  await show("api-report").click();
  const output = api.getByLabel("Output of api-report", { exact: true });
  await expect(output).toContainText("expected <b>reach</b> in src/api.txt");
  await expect(output).not.toContainText("line 61:");
  await expect(output).toContainText("line 62:");
  await expect(api).toContainText("Last 200 of 261 lines");
  const sizes = await output.evaluate((block) => ({
    inside: block.scrollWidth - block.clientWidth,
    page: document.documentElement.scrollWidth - document.documentElement.clientWidth,
    end: block.scrollHeight - block.clientHeight - block.scrollTop,
  }));
  expect(sizes.inside).toBeGreaterThan(0);
  expect(sizes.page).toBe(0);
  expect(sizes.end).toBeLessThan(2);
  await output.evaluate((block) => {
    block.scrollIntoView({ block: "center" });
  });
  await shot(page, info, "run-detail-output");
  await expectAccessible(page);

  await output.evaluate((block) => {
    block.scrollTo(40, 100);
  });
  await pollRun(page, checked);
  await expect(output).toContainText("line 62:");
  expect(await output.evaluate((block) => [block.scrollLeft, block.scrollTop])).toEqual([40, 100]);
  expect(asked.map((path) => path.split("/").at(-2))).toEqual(["api-has-reach", "api-report"]);

  const all = api.getByRole("button", { name: "Show all" });
  expect((await all.boundingBox())?.height ?? 0).toBeGreaterThanOrEqual(44);
  await all.click();
  await expect(output).toContainText("line 1:");
  await expect(api).toContainText("All 261 lines");
  expect(asked).toHaveLength(2);
});

test("the summary is on the first screen, and Details opens by keyboard and stays open @layout", async ({
  page,
}, info) => {
  await page.clock.install();
  await signIn(page, `/runs/${ids.question}`);
  const viewport = page.viewportSize();
  const nav = await page.getByRole("navigation", { name: "Primary" }).boundingBox();
  const fold = nav !== null && nav.y > 0 ? nav.y : (viewport?.height ?? 0);
  for (const key of ["say-state", "say-spent", "say-now", "say-passed", "say-rest"]) {
    const line = page.locator(`[data-key="${key}"]`);
    await expect(line).toBeVisible();
    const box = await line.boundingBox();
    expect((box?.y ?? fold) + (box?.height ?? 0)).toBeLessThanOrEqual(fold);
  }
  await shot(page, info, "run-detail-summary");

  const summary = page.locator('summary[data-key="fold:task:api"]');
  expect((await summary.boundingBox())?.height ?? 0).toBeGreaterThanOrEqual(44);
  const inside = page.getByText("code · standard-code@1").first();
  await expect(inside).toBeHidden();
  await summary.focus();
  await page.keyboard.press("Enter");
  await expect(inside).toBeVisible();
  await pollRun(page, ids.question);
  await expect(inside).toBeVisible();
  await expect(summary).toBeFocused();
  await summary.scrollIntoViewIfNeeded();
  await shot(page, info, "run-detail-details", true);
  await expectAccessible(page);
});

test("a run nothing has started on says so @layout", async ({ page }, info) => {
  await signIn(page, `/runs/${ids.running}`);
  await expect(page.getByRole("region", { name: "State" })).toContainText("running");
  for (const task of ["api", "cli", "guide"]) {
    const card = page.locator("article", { has: page.getByRole("heading", { name: task }) });
    await expect(card).toContainText("not started");
    await expect(card).toContainText("No attempt has started.");
  }
  await shot(page, info, "run-detail-bare");
});

test("reloading a deep link keeps the screen", async ({ page }) => {
  await signIn(page, `/runs/${ids.publishing}`);
  await page.reload();
  await expect(page.getByRole("heading", { name: "iso-durations", level: 1 })).toBeVisible();
  await expect(page).toHaveURL(new RegExp(`/runs/${ids.publishing}$`));
  await page.goto("/budget");
  await expect(page.getByRole("heading", { name: "Budget", level: 1 })).toBeVisible();
});

test("an unknown run says it does not exist", async ({ page }, info) => {
  await signIn(page, "/runs/99999999-aaaa-4aaa-8aaa-000000000009");
  await expect(page.getByRole("heading", { name: "Run not found" })).toBeVisible();
  await expect(page.getByRole("link", { name: "Back to runs" })).toBeVisible();
  await shot(page, info, "run-unknown");
});

test("a run with more than 200 events shows the newest first", async ({ page }) => {
  const long = await seedLongLarge();
  const afters: string[] = [];
  page.on("request", (request) => {
    const url = new URL(request.url());
    if (url.pathname.endsWith("/events")) afters.push(url.searchParams.get("after") ?? "");
  });
  await signIn(page, `/runs/${long}`);
  const history = page.locator(".timeline li");
  await expect(history).toHaveCount(451);
  await expect(history.first()).toContainText("event 450");
  await expect(history.last()).toContainText("the owner submitted this exact revision");
  expect(afters).toHaveLength(3);
  expect(afters[0]).toBe("");
});

test("a caught-up poll makes one events request and appends only what is new", async ({ page }) => {
  const long = await seedLong();
  await page.clock.install();
  await signIn(page, `/runs/${long}`);
  const history = page.locator(".timeline li");
  await expect(history).toHaveCount(31);

  const seen: { after: string | null; items: number; next: string }[] = [];
  page.on("response", (response) => {
    const url = new URL(response.url());
    if (!url.pathname.endsWith("/events")) return;
    response
      .json()
      .then((body: { items: unknown[]; next: string }) => {
        seen.push({
          after: url.searchParams.get("after"),
          items: body.items.length,
          next: body.next,
        });
      })
      .catch(() => undefined);
  });

  await advanceUntilRequest(page, (url) => url.pathname.endsWith("/events"));
  await expect.poll(() => seen.length).toBe(1);
  await quiesce(page);
  expect(seen).toHaveLength(1);
  expect(seen[0]?.after).not.toBeNull();
  expect(seen[0]?.items).toBe(0);
  expect(seen[0]?.next).toBe(seen[0]?.after);
  await expect(history).toHaveCount(31);

  await extendLong(2);
  seen.length = 0;
  await advanceUntil(page, async () => (await history.count()) === 33);
  const fetched = seen.filter((read) => read.items > 0);
  expect(fetched).toHaveLength(1);
  expect(fetched[0]?.items).toBe(2);
  expect(seen.every((read) => read.after !== null)).toBe(true);
  await expect(history.first()).toContainText("event 32");
});

test("an empty list says there are no runs yet", async ({ page }, info) => {
  await seedEmpty();
  await signIn(page);
  await expect(page.getByRole("heading", { name: "No runs yet" })).toBeVisible();
  await expect(page.locator(".run-card")).toHaveCount(0);
  await expect(page.getByText("Type /handoff in your coding agent")).toBeVisible();
  await shot(page, info, "runs-empty");
  await expectAccessible(page);
});

test("a run whose record can't be read says so, with no error and no Cancel @layout", async ({
  page,
}, info) => {
  const { failed } = await seedDamagedRun();
  const answered = page.waitForResponse((response) => response.url().endsWith(`/runs/${failed}`));
  await signIn(page, `/runs/${failed}`);
  expect((await answered).status()).toBe(200);

  const state = page.getByRole("region", { name: "State" });
  await expect(state).toContainText("Relay can't read the saved state of this run.");
  await expect(state).toContainText(`Run ${failed}`);
  await expect(state).toContainText("Relay can't cancel a run without reading its saved state.");
  await expect(page.getByRole("button", { name: "Cancel run" })).toHaveCount(0);
  await expect(page.locator(".notice")).toHaveCount(0);
  await expect(page.locator(".banner")).toHaveCount(0);
  await shot(page, info, "run-detail-damaged-record", true);
  await expectAccessible(page);
});

test("a run whose manifest can't be read shows what is known and cancels @layout", async ({
  page,
}, info) => {
  const { manifest } = await seedDamagedManifest();
  await signIn(page, `/runs/${manifest}`);

  await expect(page.getByRole("heading", { name: "manifest-damaged", level: 1 })).toBeVisible();
  const state = page.getByRole("region", { name: "State" });
  await expect(state).toContainText("Relay can't read the handoff saved for this run.");
  await expect(state).toContainText("Stored state: running");
  await expect(state).toContainText("$6.00 run budget");
  await openDetails(page, "run");
  await expect(page.locator(".timeline li").last()).toContainText("queued");
  await expect(page.locator(".timeline li").last()).toBeVisible();
  await expect(page.locator(".notice")).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Pause" })).toHaveCount(0);
  const cancel = page.getByRole("button", { name: "Cancel run" });
  expect((await cancel.boundingBox())?.height).toBeGreaterThanOrEqual(44);
  await shot(page, info, "run-detail-damaged-manifest", true);
  await expectAccessible(page);

  await cancel.click();
  await page.getByRole("button", { name: "Cancel run" }).click();
  await expect(state).toContainText(/Cancel requested/);
  await expect(page.locator(".notice")).toHaveCount(0);
  await shot(page, info, "run-detail-damaged-cancelling", true);
});

test("a running task says what its attempt is doing, and keeps the fold and focus on a poll @layout", async ({
  page,
}, info) => {
  await page.clock.install();
  const run = await seedLive();
  await signIn(page, `/runs/${run}`);
  const line = (task: string) => page.locator(`[data-key="live:${task}"]`);

  await expect(line("api")).toHaveText(
    /^Working · [67] min · last model call \d+ s ago · \$0\.42 so far$/,
  );
  await expect(line("cli")).toHaveText(
    /^Working · [67] min · no model call for [45] min · \$0\.42 so far$/,
  );
  // Three attempts at $0.42 each, one of them no longer being written about.
  await expect(page.locator('[data-key="say-spent"]')).toHaveText(
    "Spent at least $1.26 of the $6.00 budget so far.",
  );
  await shot(page, info, "run-live", true);

  await openDetails(page, "api");
  const summary = page.locator('[data-key="fold:task:api"]');
  await summary.focus();
  const before = await line("api").textContent();
  await pollRun(page, run);
  await expect(line("api")).not.toHaveText(before ?? "");
  await expect(summary).toBeFocused();
  await expect(page.locator("details", { has: summary })).toHaveAttribute("open", "");

  const overflow = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  );
  expect(overflow).toBeLessThanOrEqual(0);
  await expectAccessible(page);
});

test("a running task says what it has changed and just did, with the rest folded @layout", async ({
  page,
}, info) => {
  await page.clock.install();
  const run = await seedLive();
  await signIn(page, `/runs/${run}`);
  const block = (task: string) => page.locator(`[data-key="activity:${task}"]`);

  await expect(block("api").locator(".one")).toHaveText([
    "4 files changed, +120 −35",
    "ran uv run pytest packages/store/tests -q -k seam",
  ]);
  await expect(block("guide").locator(".one").first()).toHaveText(
    "Last heard: 4 files changed, +120 −35",
  );
  await expect(page.locator('[data-key="live:cli"]')).toBeVisible();
  await expect(block("cli")).toHaveCount(0);
  await shot(page, info, "run-live-activity", true);

  const more = page.locator('[data-key="fold:activity:api"]');
  const height = await more.evaluate((node) => node.getBoundingClientRect().height);
  expect(height).toBeGreaterThanOrEqual(44);
  const before = await block("api").boundingBox();
  await pollRun(page, run);
  expect(await block("api").boundingBox()).toEqual(before);

  await more.click();
  await expect(block("api").locator("li")).toHaveText([
    "src/store/seam.py +96 −30",
    /test_a_rather_long_module_name_for_the_seam\.py \+24 −5$/,
    "docs/seam.png, binary",
    "ran uv run pytest packages/store/tests -q -k seam",
    "edited src/store/seam.py",
    "read src/store/seam.py",
  ]);
  await pollRun(page, run);
  await expect(block("api").locator("details")).toHaveAttribute("open", "");
  const overflow = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  );
  expect(overflow).toBeLessThanOrEqual(0);
  await expectAccessible(page);
  await block("api").scrollIntoViewIfNeeded();
  await shot(page, info, "run-live-activity-open");
});

test("a task whose worker stopped writing says how long ago that was, and nothing else @layout", async ({
  page,
}, info) => {
  const run = await seedLive();
  await signIn(page, `/runs/${run}`);
  const line = page.locator('[data-key="live:guide"]');

  await expect(line).toHaveText(/^No update for [345] min\.$/);
  await line.scrollIntoViewIfNeeded();
  await shot(page, info, "run-live-stale");
});
