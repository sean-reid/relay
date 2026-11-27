// The stand-in's answers against the contract's envelopes, so the end-to-end suite is not
// agreeing with a stand-in that drifted.
import { createServer, type Server } from "node:http";
import type { AddressInfo } from "node:net";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import { finishedRuns, IDS, longRun, scenario } from "../fixtures.ts";
import { Api } from "./api.ts";
import { CLIENT_ID, signJwt } from "./idp.ts";

const ISSUER = "http://issuer.test";
let server: Server;
let base = "";
let token = "";

async function get(path: string): Promise<{ status: number; body: Record<string, unknown> }> {
  const response = await fetch(`${base}${path}`, { headers: { Authorization: `Bearer ${token}` } });
  return { status: response.status, body: (await response.json()) as Record<string, unknown> };
}

beforeAll(async () => {
  const api = new Api("http://dashboard.test", ISSUER);
  server = createServer((req, res) => {
    const chunks: Buffer[] = [];
    req.on("data", (chunk: Buffer) => chunks.push(chunk));
    req.on("end", () => {
      api.handle(req, res, Buffer.concat(chunks).toString("utf8"));
    });
  });
  await new Promise<void>((resolve) => server.listen(0, resolve));
  base = `http://localhost:${(server.address() as AddressInfo).port}`;
  const exp = Math.floor(Date.now() / 1000) + 600;
  token = signJwt({
    iss: ISSUER,
    client_id: CLIENT_ID,
    token_use: "access",
    scope: "openid relay-api/runs:read",
    exp,
  });
  await fetch(`${base}/__seed`, {
    method: "POST",
    body: JSON.stringify({ seeds: [...scenario(), ...finishedRuns(60), longRun(450)] }),
  });
});

afterAll(() => {
  server.close();
});

describe("the stand-in API", () => {
  it("refuses a request without a valid token", async () => {
    const response = await fetch(`${base}/runs`);
    expect(response.status).toBe(401);
  });

  it("lists runs as { items, next } newest first, 50 by default, with a cursor to the rest", async () => {
    const first = await get("/runs");
    expect(Object.keys(first.body).sort()).toEqual(["items", "next"]);
    const items = first.body["items"] as { submitted_at: string }[];
    expect(items).toHaveLength(50);
    const times = items.map((item) => item.submitted_at);
    expect([...times].sort().reverse()).toEqual(times);
    const next = first.body["next"] as string;
    const rest = await get(`/runs?before=${encodeURIComponent(next)}`);
    expect((rest.body["items"] as unknown[]).length).toBe(17);
    expect(rest.body["next"]).toBeNull();
  });

  it("answers a run with exactly run, tasks, candidate, and pull_request", async () => {
    const { status, body } = await get(`/runs/${IDS.publishing}`);
    expect(status).toBe(200);
    expect(Object.keys(body).sort()).toEqual(["candidate", "pull_request", "run", "tasks"]);
    const tasks = body["tasks"] as Record<string, unknown>[];
    for (const task of tasks) {
      expect(Object.keys(task).sort()).toEqual([
        "attempts",
        "checks",
        "depends_on",
        "environment",
        "id",
        "kind",
        "model_budget_usd",
        "record",
        "route_policy",
      ]);
      for (const attempt of task["attempts"] as Record<string, unknown>[]) {
        expect("evidence" in attempt).toBe(true);
      }
    }
  });

  it("answers an unknown run 404 with the documented error body", async () => {
    const { status, body } = await get(`/runs/${IDS.unknown}`);
    expect(status).toBe(404);
    expect(body["error"]).toMatchObject({ code: "unknown_run" });
  });

  it("serves events oldest first with a next that is never null", async () => {
    const first = await get(`/runs/${IDS.long}/events?limit=200`);
    expect(Object.keys(first.body).sort()).toEqual(["items", "next"]);
    const items = first.body["items"] as { rationale: string }[];
    expect(items).toHaveLength(200);
    expect(items[0]?.rationale).toBe("event 1");
    expect(typeof first.body["next"]).toBe("string");

    const second = await get(
      `/runs/${IDS.long}/events?limit=200&after=${first.body["next"] as string}`,
    );
    expect((second.body["items"] as { rationale: string }[])[0]?.rationale).toBe("event 201");

    const third = await get(
      `/runs/${IDS.long}/events?limit=200&after=${second.body["next"] as string}`,
    );
    expect(third.body["items"]).toHaveLength(50);

    const caughtUp = await get(
      `/runs/${IDS.long}/events?limit=200&after=${third.body["next"] as string}`,
    );
    expect(caughtUp.body["items"]).toEqual([]);
    expect(caughtUp.body["next"]).toBe(third.body["next"]);
  });
});
