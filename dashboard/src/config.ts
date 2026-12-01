import { POLL_BACKOFF_CAP_MS, POLL_INTERVAL_MS } from "./poll.ts";

export const POLL_INTERVAL_MIN_MS = 250;
export const POLL_INTERVAL_MAX_MS = POLL_BACKOFF_CAP_MS;

export interface Config {
  apiUrl: string;
  authUrl: string;
  clientId: string;
  scopes: string;
  pollIntervalMs: number;
}

const LOOPBACK = new Set(["localhost", "127.0.0.1", "[::1]"]);

function origin(key: string, value: string): string {
  let url: URL;
  try {
    url = new URL(value);
  } catch {
    throw new Error(`config.json ${key} is not a URL`);
  }
  const secure = url.protocol === "https:";
  const local = url.protocol === "http:" && LOOPBACK.has(url.hostname);
  if (!secure && !local) throw new Error(`config.json ${key} must be https`);
  return url.href.replace(/\/+$/, "");
}

function text(record: Record<string, unknown>, key: string): string {
  const value = record[key];
  if (typeof value !== "string" || value === "") throw new Error(`config.json lacks ${key}`);
  return value;
}

function pollInterval(record: Record<string, unknown>): number {
  const value = record["pollIntervalMs"];
  if (value === undefined) return POLL_INTERVAL_MS;
  const valid =
    typeof value === "number" &&
    Number.isInteger(value) &&
    value >= POLL_INTERVAL_MIN_MS &&
    value <= POLL_INTERVAL_MAX_MS;
  if (!valid) {
    throw new Error(
      `config.json pollIntervalMs must be an integer from ${POLL_INTERVAL_MIN_MS} to ${POLL_INTERVAL_MAX_MS}`,
    );
  }
  return value;
}

export function parseConfig(data: unknown): Config {
  if (typeof data !== "object" || data === null) throw new Error("config.json is not an object");
  const record = data as Record<string, unknown>;
  return {
    apiUrl: origin("apiUrl", text(record, "apiUrl")),
    authUrl: origin("authUrl", text(record, "authUrl")),
    clientId: text(record, "clientId"),
    scopes: text(record, "scopes"),
    pollIntervalMs: pollInterval(record),
  };
}

export async function loadConfig(fetcher: typeof fetch = fetch): Promise<Config> {
  const response = await fetcher("/config.json", { cache: "no-store" });
  if (!response.ok) throw new Error(`config.json answered ${response.status}`);
  return parseConfig(await response.json());
}
