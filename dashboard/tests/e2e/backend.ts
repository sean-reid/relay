// The seam between the suite and whatever serves the API and the identity provider. Against the
// stand-in these are its control endpoints. Against the real API, the URLs come from the
// environment and `seed` is the only function that has to change: it must leave exactly these runs.
import type { Seed } from "../fixtures.ts";

export const urls = {
  dashboard: process.env["E2E_DASHBOARD_URL"] ?? "http://localhost:47173",
  api: process.env["E2E_API_URL"] ?? "http://localhost:47174",
  auth: process.env["E2E_AUTH_URL"] ?? "http://localhost:47175",
};

export const standin = process.env["E2E_DASHBOARD_URL"] === undefined;

export async function seed(seeds: Seed[]): Promise<void> {
  const response = await fetch(`${urls.api}/__seed`, {
    method: "POST",
    body: JSON.stringify({ seeds }),
  });
  if (!response.ok) throw new Error(`seeding answered ${response.status}`);
}

export async function idpMode(mode: Record<string, unknown>): Promise<void> {
  await fetch(`${urls.auth}/__mode`, { method: "POST", body: JSON.stringify(mode) });
}

export async function idpState(): Promise<{
  tokenRequests: { grant: string }[];
  revoked: string[];
}> {
  return (await (await fetch(`${urls.auth}/__stats`)).json()) as {
    tokenRequests: { grant: string }[];
    revoked: string[];
  };
}

export async function apiLog(): Promise<{ path: string; authorized: boolean }[]> {
  return (await (await fetch(`${urls.api}/__log`)).json()) as {
    path: string;
    authorized: boolean;
  }[];
}
