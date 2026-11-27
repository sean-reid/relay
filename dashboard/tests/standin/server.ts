// Stand-in for the dashboard origin, the API, and Cognito's hosted UI, for the end-to-end suite.
// Three listeners, so the browser sees three origins as it does in a deployment.
import { createServer, type IncomingMessage, type Server, type ServerResponse } from "node:http";
import { readFile, stat } from "node:fs/promises";
import { extname, join, normalize } from "node:path";
import { Api } from "./api.ts";
import { CLIENT_ID, Idp } from "./idp.ts";

const DIST = process.env["DASHBOARD_DIST"] ?? join(import.meta.dirname, "../../dist");
const DASHBOARD_PORT = Number(process.env["STANDIN_DASHBOARD_PORT"] ?? 47173);
const API_PORT = Number(process.env["STANDIN_API_PORT"] ?? 47174);
const IDP_PORT = Number(process.env["STANDIN_IDP_PORT"] ?? 47175);
const dashboardUrl = `http://localhost:${DASHBOARD_PORT}`;
const apiUrl = `http://localhost:${API_PORT}`;
const authUrl = `http://localhost:${IDP_PORT}`;

// The policy proposed for the CloudFront response headers policy, with this run's origins.
const CSP = [
  "default-src 'none'",
  "script-src 'self'",
  "style-src 'self'",
  "img-src 'self'",
  "font-src 'self'",
  `connect-src 'self' ${apiUrl} ${authUrl}`,
  "manifest-src 'self'",
  "worker-src 'self'",
  "base-uri 'none'",
  "form-action 'none'",
  "frame-ancestors 'none'",
].join("; ");

const idp = new Idp(authUrl, dashboardUrl);
const api = new Api(dashboardUrl, authUrl);

const TYPES: Record<string, string> = {
  ".html": "text/html; charset=utf-8",
  ".js": "text/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".json": "application/json",
  ".webmanifest": "application/manifest+json",
  ".svg": "image/svg+xml",
  ".png": "image/png",
};

// The same rule as the CloudFront function: a path with a file extension is a file, anything
// else is the shell.
const FILE =
  /\.(js|mjs|css|map|json|txt|html|ico|png|jpg|jpeg|gif|svg|webp|avif|woff|woff2|ttf|webmanifest|xml)$/i;

let shellDelayMs = 0;

async function serveDashboard(req: IncomingMessage, res: ServerResponse): Promise<void> {
  const url = new URL(req.url ?? "/", dashboardUrl);
  if (url.pathname === "/__delay" && req.method === "POST") {
    shellDelayMs = Number(new URL(req.url ?? "", dashboardUrl).searchParams.get("ms") ?? 0);
    res.writeHead(200);
    res.end("{}");
    return;
  }
  if (url.pathname === "/config.json") {
    res.writeHead(200, { "Content-Type": "application/json", "Cache-Control": "no-store" });
    res.end(
      JSON.stringify({
        apiUrl,
        authUrl,
        clientId: CLIENT_ID,
        scopes: "openid email relay-api/runs:read relay-api/runs:write",
      }),
    );
    return;
  }
  const requested = FILE.test(url.pathname) ? url.pathname : "/index.html";
  if (!FILE.test(url.pathname) && shellDelayMs > 0) {
    await new Promise((resolve) => setTimeout(resolve, shellDelayMs));
  }
  const file = join(DIST, normalize(requested).replace(/^(\.\.[/\\])+/, ""));
  try {
    if (!(await stat(file)).isFile()) throw new Error("not a file");
    const cache = requested.startsWith("/assets/")
      ? "public, max-age=31536000, immutable"
      : "no-cache";
    res.writeHead(200, {
      "Content-Type": TYPES[extname(file)] ?? "application/octet-stream",
      "Cache-Control": cache,
      "Content-Security-Policy": CSP,
      "X-Content-Type-Options": "nosniff",
      "Referrer-Policy": "no-referrer",
    });
    res.end(await readFile(file));
  } catch {
    res.writeHead(404);
    res.end("not found");
  }
}

async function body(req: IncomingMessage): Promise<string> {
  const chunks: Buffer[] = [];
  for await (const chunk of req) chunks.push(chunk as Buffer);
  return Buffer.concat(chunks).toString("utf8");
}

function listen(
  port: number,
  handler: (req: IncomingMessage, res: ServerResponse) => Promise<void> | void,
): Server {
  const server = createServer((req, res) => {
    Promise.resolve(handler(req, res)).catch((error: unknown) => {
      console.error(error);
      res.writeHead(500);
      res.end("standin error");
    });
  });
  server.listen(port);
  return server;
}

listen(DASHBOARD_PORT, serveDashboard);

listen(API_PORT, async (req, res) => {
  api.handle(req, res, await body(req));
});

listen(IDP_PORT, async (req, res) => {
  const url = new URL(req.url ?? "/", authUrl);
  const text = await body(req);
  if (url.pathname === "/__mode" && req.method === "POST") {
    Object.assign(idp.state, JSON.parse(text));
    res.writeHead(200, { "Access-Control-Allow-Origin": "*" });
    res.end("{}");
    return;
  }
  if (url.pathname === "/__stats") {
    res.writeHead(200, { "Content-Type": "application/json", "Access-Control-Allow-Origin": "*" });
    res.end(JSON.stringify(idp.state));
    return;
  }
  if (!(await idp.handle(req, res, text))) {
    res.writeHead(404);
    res.end("not found");
  }
});

console.log(`standin ready: dashboard ${dashboardUrl} api ${apiUrl} auth ${authUrl}`);
