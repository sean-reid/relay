export interface Config {
  apiUrl: string;
  authUrl: string;
  issuer: string;
  clientId: string;
  scopes: string;
}

const KEYS = ["apiUrl", "authUrl", "issuer", "clientId", "scopes"] as const;

export function parseConfig(data: unknown): Config {
  if (typeof data !== "object" || data === null) throw new Error("config.json is not an object");
  const record = data as Record<string, unknown>;
  const out: Partial<Record<(typeof KEYS)[number], string>> = {};
  for (const key of KEYS) {
    const value = record[key];
    if (typeof value !== "string" || value === "") throw new Error(`config.json lacks ${key}`);
    out[key] = key === "scopes" || key === "clientId" ? value : value.replace(/\/+$/, "");
  }
  return out as Config;
}

export async function loadConfig(fetcher: typeof fetch = fetch): Promise<Config> {
  const response = await fetcher("/config.json", { cache: "no-store" });
  if (!response.ok) throw new Error(`config.json answered ${response.status}`);
  return parseConfig(await response.json());
}
