import { idpMode, idpState, seedDefault, urls } from "./backend.ts";
import { expect, expectAccessible, shot, signIn, test } from "./helpers.ts";

test.beforeEach(async () => {
  await seedDefault();
});

test("signed out, the owner sees a sign-in screen and nothing from the API", async ({
  page,
}, info) => {
  await page.goto("/");
  await expect(page.getByRole("heading", { name: "Sign in to relay" })).toBeVisible();
  await expect(page.getByRole("navigation", { name: "Primary" })).toHaveCount(0);
  await shot(page, info, "login");
  await expectAccessible(page);
});

test("login goes to the authorize endpoint with PKCE and returns signed in", async ({ page }) => {
  const authorize = page.waitForRequest((r) => r.url().startsWith(`${urls.auth}/oauth2/authorize`));
  await page.goto("/");
  await page.getByRole("button", { name: "Sign in" }).click();
  const query = new URL((await authorize).url()).searchParams;
  expect(query.get("response_type")).toBe("code");
  expect(query.get("code_challenge_method")).toBe("S256");
  expect(query.get("code_challenge")).toMatch(/^[A-Za-z0-9_-]{43}$/);
  expect(query.get("redirect_uri")).toBe(`${urls.dashboard}/`);
  expect(query.get("scope")).toBe("openid email relay-api/runs:read relay-api/runs:write");
  expect(query.get("state")).toMatch(/^[A-Za-z0-9_-]{43}$/);
  expect(query.get("nonce")).toMatch(/^[A-Za-z0-9_-]{43}$/);

  await expect(page.getByRole("heading", { name: "Runs", level: 1 })).toBeVisible();
  await expect(page.getByText("owner@example.com")).toBeVisible();
  expect(new URL(page.url()).search).toBe("");
});

test("the API gets the access token as a bearer, and only the refresh token is stored", async ({
  page,
}) => {
  const sent: (string | undefined)[] = [];
  page.on("request", (request) => {
    if (request.url().startsWith(urls.api) && request.method() === "GET") {
      sent.push(request.headers()["authorization"]);
    }
  });
  await signIn(page);
  await expect(page.locator(".run-card").first()).toBeVisible();
  expect(sent.length).toBeGreaterThan(0);
  for (const header of sent) expect(header).toMatch(/^Bearer [\w-]+\.[\w-]+\.[\w-]+$/);
  const stored = await page.evaluate(() => ({
    local: Object.entries(localStorage),
    session: Object.entries(sessionStorage),
  }));
  expect(stored.local.map(([key]) => key)).toEqual(["relay.refresh"]);
  expect(JSON.stringify(stored)).not.toContain("eyJ");
  expect(stored.session).toEqual([]);
});

test("a deep link survives the sign-in round trip", async ({ page }) => {
  const ids = await seedDefault();
  await signIn(page, `/runs/${ids.publishing}`);
  await expect(page).toHaveURL(new RegExp(`/runs/${ids.publishing}$`));
  await expect(page.getByRole("heading", { name: "iso-durations", level: 1 })).toBeVisible();
});

test("a link to one question survives the sign-in round trip", async ({ page }) => {
  const ids = await seedDefault();
  const anchor = `question-${ids.question}-api-1-1`;
  await signIn(page, `/questions#${anchor}`);
  await expect(page).toHaveURL(new RegExp(`/questions#${anchor}$`));
  await expect(page.locator(`[id='${anchor}']`)).toBeFocused();
});

test("the session survives a restart through the refresh token", async ({ page }) => {
  await signIn(page);
  await page.evaluate(() => {
    sessionStorage.clear();
  });
  await page.reload();
  await expect(page.getByRole("heading", { name: "Runs", level: 1 })).toBeVisible();
  await expect(page.getByText("owner@example.com")).toBeVisible();
});

test("a denied sign-in says so and offers to try again", async ({ page }, info) => {
  await idpMode({ authorize_mode: "error" });
  await page.goto("/");
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("heading", { name: "Sign-in failed" })).toBeVisible();
  await expect(page.getByText("the owner said no")).toBeVisible();
  await expect(page.getByRole("button", { name: "Sign in" })).toBeVisible();
  await shot(page, info, "login-denied");
});

test("a callback this browser did not start is refused", async ({ page }) => {
  await page.goto("/?code=forged&state=forged");
  await expect(page.getByRole("heading", { name: "Sign-in failed" })).toBeVisible();
  expect(new URL(page.url()).search).toBe("");
});

test("an ended session shows the expired state", async ({ page }, info) => {
  await signIn(page);
  await page.evaluate(() => {
    localStorage.setItem("relay.refresh", "revoked-or-unknown");
  });
  await page.reload();
  await expect(page.getByRole("heading", { name: "Session ended" })).toBeVisible();
  await shot(page, info, "login-expired");
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("navigation", { name: "Primary" })).toBeVisible();
});

test("sign out revokes the refresh token, clears storage, and ends the hosted session", async ({
  page,
}) => {
  await signIn(page);
  const token = await page.evaluate(() => localStorage.getItem("relay.refresh"));
  await page.getByRole("button", { name: "Sign out" }).click();
  await expect(page.getByRole("heading", { name: "Sign in to relay" })).toBeVisible();
  await expect(page).toHaveURL(`${urls.dashboard}/`);
  expect(await page.evaluate(() => localStorage.length)).toBe(0);
  const state = await idpState();
  expect(state.revoked).toContain(token);
  expect(state.logouts).toContain(`${urls.dashboard}/`);
  await page.reload();
  await expect(page.getByRole("heading", { name: "Sign in to relay" })).toBeVisible();
});

test("a failed revoke is said in one line and the hosted session is left alone", async ({
  page,
}, info) => {
  await signIn(page);
  await idpMode({ revoke_status: 500 });
  const logouts = (await idpState()).logouts.length;
  await page.getByRole("button", { name: "Sign out" }).click();
  await expect(page.getByRole("heading", { name: "Signed out" })).toBeVisible();
  await expect(page.getByText(/did not confirm/)).toBeVisible();
  expect(await page.evaluate(() => localStorage.length)).toBe(0);
  expect((await idpState()).logouts).toHaveLength(logouts);
  await shot(page, info, "login-revoke-failed");
});

test("signing out in one tab signs the other tab out", async ({ page, context }) => {
  await signIn(page);
  const other = await context.newPage();
  await other.goto("/");
  await expect(other.getByRole("navigation", { name: "Primary" })).toBeVisible();
  await page.getByRole("button", { name: "Sign out" }).click();
  await expect(other.getByRole("heading", { name: "Signed out" })).toBeVisible();
  await expect(other.getByText("You signed out in another tab.")).toBeVisible();
});

test("the access token is refreshed before it expires", async ({ page }) => {
  await idpMode({ expires_in: 70 });
  await page.clock.install();
  await signIn(page);
  const refreshes = async (): Promise<number> =>
    (await idpState()).tokenRequests.filter((grant) => grant === "refresh_token").length;
  const before = await refreshes();
  await page.clock.fastForward(60_000);
  await expect.poll(refreshes).toBeGreaterThan(before);
  await expect(page.getByRole("heading", { name: "Runs", level: 1 })).toBeVisible();
});

async function savedBudget(page: Parameters<typeof signIn>[0]): Promise<string[]> {
  return page.evaluate(() =>
    Object.keys(localStorage).filter((key) => key.startsWith("relay.memo.")),
  );
}

async function openBudget(page: Parameters<typeof signIn>[0]): Promise<void> {
  await signIn(page, "/budget");
  await expect(page.getByRole("region", { name: "Spent or held this month" })).toBeVisible();
  await expect.poll(() => savedBudget(page)).not.toEqual([]);
}

test("the budget saved on the device goes when the owner signs out", async ({ page }) => {
  await openBudget(page);
  await page.getByRole("button", { name: "Sign out" }).click();
  await expect(page.getByRole("heading", { name: "Sign in to relay" })).toBeVisible();
  expect(await savedBudget(page)).toEqual([]);
});

test("the budget saved on the device goes when the session expires", async ({ page }) => {
  await openBudget(page);
  await page.evaluate(() => {
    localStorage.setItem("relay.refresh", "revoked-or-unknown");
  });
  await page.reload();
  await expect(page.getByRole("heading", { name: "Session ended" })).toBeVisible();
  expect(await savedBudget(page)).toEqual([]);
});

test("the budget saved on the device goes when another tab signs out", async ({
  page,
  context,
}) => {
  await openBudget(page);
  const other = await context.newPage();
  await other.goto("/budget");
  await expect(other.getByRole("region", { name: "Spent or held this month" })).toBeVisible();
  await page.getByRole("button", { name: "Sign out" }).click();
  await expect(other.getByRole("heading", { name: "Signed out" })).toBeVisible();
  expect(await savedBudget(other)).toEqual([]);
});
