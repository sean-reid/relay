import type { IncomingMessage, ServerResponse } from "node:http";
import type { Seed } from "../fixtures.ts";
import { verifyAccess } from "./idp.ts";

export interface Logged {
  method: string;
  path: string;
  authorized: boolean;
}

const encode = (value: string): string => Buffer.from(value).toString("base64url");
const decode = (value: string): string => Buffer.from(value, "base64url").toString("utf8");

// The events route always names the last event returned, or echoes `after` when nothing is newer.
function page<T>(items: T[], limit: number, start: number): { items: T[]; next: string } {
  const slice = items.slice(start, start + limit);
  const end = start + slice.length;
  return { items: slice, next: encode(String(end)) };
}

export class Api {
  seeds: Seed[] = [];
  readonly log: Logged[] = [];
  private readonly dashboard: string;
  private readonly issuer: string;

  constructor(dashboard: string, issuer: string) {
    this.dashboard = dashboard;
    this.issuer = issuer;
  }

  private send(
    res: ServerResponse,
    status: number,
    body: unknown,
    headers: Record<string, string> = {},
  ): void {
    res.writeHead(status, {
      "Content-Type": "application/json",
      "Access-Control-Allow-Origin": this.dashboard,
      "Access-Control-Expose-Headers": "retry-after",
      "Cache-Control": "no-store",
      ...headers,
    });
    res.end(JSON.stringify(body));
  }

  private error(res: ServerResponse, status: number, code: string, message: string): void {
    this.send(res, status, { error: { code, message } });
  }

  handle(req: IncomingMessage, res: ServerResponse, body: string): void {
    const url = new URL(req.url ?? "/", "http://api.local");
    const method = req.method ?? "GET";
    if (method === "OPTIONS") {
      res.writeHead(204, {
        "Access-Control-Allow-Origin": this.dashboard,
        "Access-Control-Allow-Methods": "GET, POST, PUT, PATCH, DELETE, OPTIONS",
        "Access-Control-Allow-Headers": "authorization, content-type",
        "Access-Control-Max-Age": "3600",
      });
      res.end();
      return;
    }
    if (url.pathname === "/__seed" && method === "POST") {
      this.seeds = (JSON.parse(body) as { seeds: Seed[] }).seeds;
      this.log.length = 0;
      this.send(res, 200, { seeded: this.seeds.length });
      return;
    }
    if (url.pathname === "/__log") {
      this.send(res, 200, this.log);
      return;
    }
    const header = req.headers.authorization ?? "";
    const token = header.startsWith("Bearer ") ? header.slice(7) : "";
    const verified = verifyAccess(token, this.issuer, Date.now());
    this.log.push({ method, path: url.pathname + url.search, authorized: verified.ok });
    if (!verified.ok) {
      this.send(res, 401, { message: "Unauthorized" });
      return;
    }
    const needed = method === "GET" ? "relay-api/runs:read" : "relay-api/runs:write";
    if (!verified.scope.includes(needed)) {
      this.send(res, 403, { message: "Forbidden" });
      return;
    }
    this.route(method, url, res);
  }

  private sorted(): Seed[] {
    return [...this.seeds].sort((a, b) =>
      String(b.run["submitted_at"]).localeCompare(String(a.run["submitted_at"])),
    );
  }

  private route(method: string, url: URL, res: ServerResponse): void {
    const path = url.pathname;
    if (method === "GET" && path === "/health") return this.send(res, 200, { version: "0.0.0" });
    if (method === "GET" && path === "/runs") return this.listRuns(url, res);
    const detail = /^\/runs\/([^/]+)(\/events)?$/.exec(path);
    if (method === "GET" && detail?.[1] !== undefined) {
      const id = decodeURIComponent(detail[1]);
      const seed = this.seeds.find((s) => s.run["run_id"] === id);
      if (!seed) return this.error(res, 404, "unknown_run", `No run ${id} exists.`);
      if (detail[2] === undefined) {
        const report = {
          run: seed.run,
          tasks: seed.tasks,
          candidate: seed.candidate,
          pull_request: seed.pull_request,
        };
        return this.send(res, 200, report);
      }
      const limit = Math.min(200, Number(url.searchParams.get("limit") ?? 50));
      const after = url.searchParams.get("after");
      return this.send(
        res,
        200,
        page(seed.events, limit, after === null ? 0 : Number(decode(after))),
      );
    }
    this.error(res, 404, "not_found", "No such route.");
  }

  private listRuns(url: URL, res: ServerResponse): void {
    const limit = Math.min(200, Number(url.searchParams.get("limit") ?? 50));
    const states = url.searchParams.getAll("state");
    const before = url.searchParams.get("before");
    let runs = this.sorted().map((s) => s.run);
    if (states.length > 0) runs = runs.filter((r) => states.includes(String(r["state"])));
    if (before !== null) {
      const cut = decode(before);
      const index = runs.findIndex(
        (r) => `${String(r["submitted_at"])}#${String(r["run_id"])}` === cut,
      );
      runs = runs.slice(index + 1);
    }
    const items = runs.slice(0, limit);
    const last = items.at(-1);
    const more = runs.length > items.length && last !== undefined;
    this.send(res, 200, {
      items,
      next: more ? encode(`${String(last["submitted_at"])}#${String(last["run_id"])}`) : null,
    });
  }
}
