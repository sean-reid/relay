import { TASK_STATES } from "../../src/api/validate.ts";
import { seedControl, seedDamagedRun, seedDefault, seedLong, urls } from "./backend.ts";
import { bearerOf, expect, signIn, test } from "./helpers.ts";

// The API's answers checked against the contract, with the token the page itself holds.

test("the list and run detail answer in the contract's envelopes", async ({ page, request }) => {
  const ids = await seedDefault();
  const bearer = bearerOf(page, urls.api);
  await signIn(page);
  const headers = { Authorization: await bearer };

  const list = await request.get(`${urls.api}/runs?limit=50`, { headers });
  expect(list.status()).toBe(200);
  const runs = (await list.json()) as {
    items: { run: Record<string, unknown>; summary: Record<string, unknown> | null }[];
    next: string | null;
  };
  expect(Object.keys(runs).sort()).toEqual(["items", "next"]);
  const times = runs.items.map((item) => String(item.run["submitted_at"]));
  expect([...times].sort().reverse()).toEqual(times);
  for (const item of runs.items) expect(Object.keys(item).sort()).toEqual(["run", "summary"]);
  const held = runs.items.find((item) => item.run["run_id"] === ids.publishing)?.summary;
  expect(Object.keys(held ?? {}).sort()).toEqual([
    "attempts",
    "blocker",
    "run_id",
    "schema_version",
    "settled_usd",
    "tasks",
    "updated_at",
  ]);
  expect(Object.keys(held?.["tasks"] ?? {}).sort()).toEqual([...TASK_STATES].sort());
  const bare = runs.items.find((item) => item.run["run_id"] === ids.failed);
  expect(bare?.summary).toBeNull();

  const detail = await request.get(`${urls.api}/runs/${ids.publishing}`, { headers });
  const body = (await detail.json()) as {
    tasks: { attempts: Record<string, unknown>[] }[];
  } & Record<string, unknown>;
  expect(Object.keys(body).sort()).toEqual([
    "candidate",
    "control",
    "control_damaged",
    "damaged",
    "hints",
    "publish_request",
    "pull_request",
    "questions",
    "run",
    "tasks",
  ]);
  expect(Array.isArray(body["questions"])).toBe(true);
  expect(body["damaged"]).toEqual([]);
  expect(body["hints"]).toEqual([]);
  for (const task of body.tasks) {
    for (const attempt of task.attempts) expect("evidence" in attempt).toBe(true);
  }

  const waiting = await request.get(`${urls.api}/questions?limit=50`, { headers });
  expect(waiting.status()).toBe(200);
  const asked = (await waiting.json()) as Record<string, unknown>;
  expect(Object.keys(asked).sort()).toEqual(["damaged", "items", "next"]);
  const items = asked["items"] as {
    question: Record<string, unknown>;
    run: Record<string, unknown>;
  }[];
  expect(items.length).toBeGreaterThan(0);
  for (const item of items) {
    expect(Object.keys(item).sort()).toEqual(["question", "run"]);
    expect(Object.keys(item.run).sort()).toEqual(["project_id", "run_id", "state"]);
    expect(Object.keys(item.question).sort()).toEqual([
      "answer",
      "answered_at",
      "answered_by",
      "asked_at",
      "asked_by",
      "attempt_id",
      "choices",
      "kind",
      "question_id",
      "run_id",
      "schema_version",
      "state",
      "task_id",
      "text",
      "version",
    ]);
    expect(item.question["state"]).toBe("pending");
  }
  expect(asked["damaged"]).toEqual([]);
  expect(asked["next"]).toBeNull();
  const ofRun = await request.get(`${urls.api}/runs/${ids.publishing}/questions`, { headers });
  expect(ofRun.status()).toBe(200);
  const kept = (await ofRun.json()) as Record<string, unknown>;
  expect(Object.keys(kept).sort()).toEqual(["damaged", "items"]);
  expect(Array.isArray(kept["items"])).toBe(true);
  const waitingRun = await request.get(`${urls.api}/runs/${ids.question}/questions`, { headers });
  expect(waitingRun.status()).toBe(200);
  const asking = (await waitingRun.json()) as { items: Record<string, unknown>[] };
  expect(asking.items.length).toBeGreaterThan(0);
  for (const question of asking.items) {
    expect(Object.keys(question).sort()).toEqual(Object.keys(items[0]?.question ?? {}).sort());
  }

  const unknown = await request.get(`${urls.api}/runs/99999999-aaaa-4aaa-8aaa-000000000009`, {
    headers,
  });
  expect(unknown.status()).toBe(404);
  expect(((await unknown.json()) as { error: { code: string } }).error.code).toBe("unknown_run");
});

test("a damaged run answers in the detail envelope, and its other routes in the error shape", async ({
  page,
  request,
}) => {
  const { failed } = await seedDamagedRun();
  const bearer = bearerOf(page, urls.api);
  await signIn(page);
  const headers = { Authorization: await bearer };

  const detail = await request.get(`${urls.api}/runs/${failed}`, { headers });
  expect(detail.status()).toBe(200);
  const body = (await detail.json()) as Record<string, unknown>;
  expect(Object.keys(body).sort()).toEqual([
    "candidate",
    "control",
    "control_damaged",
    "damaged",
    "hints",
    "publish_request",
    "pull_request",
    "questions",
    "run",
    "tasks",
    "unreadable",
  ]);
  expect(body["run"]).toEqual({ run_id: failed, state: "damaged" });
  expect(body["unreadable"]).toEqual({ part: "record", state: null, cancel: false });

  for (const path of ["report", "events", "questions"]) {
    const response = await request.get(`${urls.api}/runs/${failed}/${path}`, { headers });
    expect(response.status()).toBe(409);
    expect(((await response.json()) as { error: { code: string } }).error.code).toBe(
      "damaged_record",
    );
  }
});

test("events always answer with a next, and a caught-up read echoes it", async ({
  page,
  request,
}) => {
  const long = await seedLong();
  const bearer = bearerOf(page, urls.api);
  await signIn(page);
  const headers = { Authorization: await bearer };

  const first = await request.get(`${urls.api}/runs/${long}/events?limit=10`, { headers });
  const page1 = (await first.json()) as { items: unknown[]; next: string };
  expect(Object.keys(page1).sort()).toEqual(["items", "next"]);
  expect(page1.items).toHaveLength(10);
  expect(typeof page1.next).toBe("string");
  const rest = await request.get(`${urls.api}/runs/${long}/events?limit=200&after=${page1.next}`, {
    headers,
  });
  const page2 = (await rest.json()) as { items: unknown[]; next: string };
  expect(page2.items).toHaveLength(21);
  const caught = await request.get(
    `${urls.api}/runs/${long}/events?limit=200&after=${page2.next}`,
    { headers },
  );
  const page3 = (await caught.json()) as { items: unknown[]; next: string };
  expect(page3.items).toEqual([]);
  expect(page3.next).toBe(page2.next);
});

test("a preflight from the dashboard needs no token, and any other request still does", async ({
  request,
}) => {
  const preflight = await request.fetch(`${urls.api}/runs`, {
    method: "OPTIONS",
    headers: {
      Origin: urls.dashboard,
      "Access-Control-Request-Method": "GET",
      "Access-Control-Request-Headers": "authorization",
    },
  });
  expect(preflight.status()).toBe(204);
  expect(preflight.headers()["access-control-allow-origin"]).toBe(urls.dashboard);

  const bare = await request.get(`${urls.api}/runs`, { headers: { Origin: urls.dashboard } });
  expect(bare.status()).toBe(401);
  expect(bare.headers()["access-control-allow-origin"]).toBe(urls.dashboard);

  const stranger = await request.fetch(`${urls.api}/runs`, {
    method: "OPTIONS",
    headers: {
      Origin: "https://evil.example.com",
      "Access-Control-Request-Method": "GET",
    },
  });
  expect(stranger.status()).toBe(401);
  expect(stranger.headers()["access-control-allow-origin"]).toBeUndefined();
});

test("the control routes answer in the contract's shapes and refuse with its codes", async ({
  page,
  request,
}) => {
  const ids = await seedControl();
  const bearer = bearerOf(page, urls.api);
  await signIn(page);
  const headers = { Authorization: await bearer };
  const post = (path: string) => request.post(`${urls.api}${path}`, { headers });
  const codeOf = async (response: Awaited<ReturnType<typeof post>>) =>
    ((await response.json()) as { error: { code: string } }).error.code;

  const STORE = ["changed_at", "changed_by", "paused", "schema_version", "spans", "version"];
  const read = await request.get(`${urls.api}/control`, { headers });
  expect(read.status()).toBe(200);
  const open = (await read.json()) as Record<string, unknown>;
  expect(Object.keys(open).sort()).toEqual(STORE);
  expect(open["paused"]).toBe(false);
  expect(open["spans"]).toEqual([]);

  const held = await post("/control/pause");
  expect(held.status()).toBe(202);
  const paused = (await held.json()) as { paused: boolean; spans: [string, string | null][] };
  expect(Object.keys(paused).sort()).toEqual(STORE);
  expect(paused.paused).toBe(true);
  expect(paused.spans).toHaveLength(1);
  expect(paused.spans[0]?.[1]).toBeNull();
  expect((await post("/control/pause")).status()).toBe(200);
  const lifted = (await (await post("/control/resume")).json()) as typeof paused;
  expect(lifted.paused).toBe(false);
  expect(typeof lifted.spans[0]?.[1]).toBe("string");

  const RUN = [
    "pending",
    "requested_at",
    "requested_by",
    "run_id",
    "schema_version",
    "version",
    "wanted",
  ];
  const asked = await post(`/runs/${ids.running}/pause`);
  expect(asked.status()).toBe(202);
  const pause = (await asked.json()) as Record<string, unknown>;
  expect(Object.keys(pause).sort()).toEqual(RUN);
  expect(pause["wanted"]).toBe("paused");
  expect(pause["pending"]).toBe(true);
  expect(Object.keys(pause["requested_by"] as object).sort()).toEqual(["id", "kind"]);
  const again = await post(`/runs/${ids.running}/pause`);
  expect(again.status()).toBe(200);
  expect(((await again.json()) as { version: number }).version).toBe(pause["version"]);

  const detail = (await (
    await request.get(`${urls.api}/runs/${ids.running}`, { headers })
  ).json()) as {
    control: Record<string, unknown>;
    control_damaged: boolean;
  };
  expect(Object.keys(detail.control).sort()).toEqual(RUN);
  expect(detail.control["pending"]).toBe(true);
  expect(detail.control_damaged).toBe(false);
  const damaged = (await (
    await request.get(`${urls.api}/runs/${ids.damaged}`, { headers })
  ).json()) as {
    control: unknown;
    control_damaged: boolean;
  };
  expect(damaged.control).toBeNull();
  expect(damaged.control_damaged).toBe(true);

  const resumed = (await (await post(`/runs/${ids.running}/resume`)).json()) as {
    wanted: string;
    pending: boolean;
  };
  expect(resumed.wanted).toBe("running");
  expect(resumed.pending).toBe(false);
  expect((await post(`/runs/${ids.running}/cancel`)).status()).toBe(202);
  const blocked = await post(`/runs/${ids.running}/pause`);
  expect(blocked.status()).toBe(409);
  expect(await codeOf(blocked)).toBe("cancelling");

  const ended = await post(`/runs/${ids.failed}/pause`);
  expect(ended.status()).toBe(409);
  expect(await codeOf(ended)).toBe("run_finished");
  const idle = await post(`/runs/${ids.question}/resume`);
  expect(idle.status()).toBe(409);
  expect(await codeOf(idle)).toBe("not_paused");
  const broken = await post(`/runs/${ids.damaged}/pause`);
  expect(broken.status()).toBe(409);
  expect(await codeOf(broken)).toBe("damaged_control");
});
