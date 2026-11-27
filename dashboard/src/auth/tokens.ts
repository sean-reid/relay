import type { Config } from "../config.ts";

export const REQUEST_TIMEOUT_MS = 20_000;

export interface Tokens {
  accessToken: string;
  idToken: string | null;
  refreshToken: string | null;
  expiresInSeconds: number;
}

export class TokenError extends Error {
  readonly rejected: boolean;
  constructor(message: string, rejected: boolean) {
    super(message);
    this.name = "TokenError";
    this.rejected = rejected;
  }
}

async function post(
  config: Config,
  path: string,
  body: Record<string, string>,
  fetcher: typeof fetch,
): Promise<Response> {
  try {
    return await fetcher(`${config.authUrl}${path}`, {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: new URLSearchParams(body).toString(),
      cache: "no-store",
      signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS),
    });
  } catch {
    throw new TokenError("The sign-in service could not be reached.", false);
  }
}

/** Only a 401, or a 400 naming invalid_grant, means the token itself was refused. */
async function isRejection(response: Response): Promise<boolean> {
  if (response.status === 401) return true;
  if (response.status !== 400) return false;
  try {
    const body = (await response.json()) as { error?: unknown };
    return body.error === "invalid_grant";
  } catch {
    return false;
  }
}

async function readTokens(response: Response): Promise<Tokens> {
  if (!response.ok) {
    if (await isRejection(response)) {
      throw new TokenError("The sign-in service refused the request.", true);
    }
    throw new TokenError("The sign-in service could not answer just now.", false);
  }
  const data = (await response.json()) as Record<string, unknown>;
  const access = data["access_token"];
  const expires = data["expires_in"];
  if (typeof access !== "string" || typeof expires !== "number") {
    throw new TokenError("The sign-in service answered with something unexpected.", false);
  }
  const text = (key: string): string | null => {
    const value = data[key];
    return typeof value === "string" ? value : null;
  };
  return {
    accessToken: access,
    idToken: text("id_token"),
    refreshToken: text("refresh_token"),
    expiresInSeconds: expires,
  };
}

export async function exchangeCode(
  config: Config,
  code: string,
  verifier: string,
  redirectUri: string,
  fetcher: typeof fetch = fetch,
): Promise<Tokens> {
  const response = await post(
    config,
    "/oauth2/token",
    {
      grant_type: "authorization_code",
      client_id: config.clientId,
      code,
      redirect_uri: redirectUri,
      code_verifier: verifier,
    },
    fetcher,
  );
  return readTokens(response);
}

export async function refreshTokens(
  config: Config,
  refreshToken: string,
  fetcher: typeof fetch = fetch,
): Promise<Tokens> {
  const response = await post(
    config,
    "/oauth2/token",
    { grant_type: "refresh_token", client_id: config.clientId, refresh_token: refreshToken },
    fetcher,
  );
  return readTokens(response);
}

export async function revokeToken(
  config: Config,
  refreshToken: string,
  fetcher: typeof fetch = fetch,
): Promise<boolean> {
  try {
    const response = await post(
      config,
      "/oauth2/revoke",
      { client_id: config.clientId, token: refreshToken },
      fetcher,
    );
    return response.ok;
  } catch (error) {
    console.warn("revoking the refresh token failed", error);
    return false;
  }
}

export function claims(jwt: string): Record<string, unknown> {
  const part = jwt.split(".")[1];
  if (part === undefined) return {};
  try {
    const padded = part.replaceAll("-", "+").replaceAll("_", "/");
    const bytes = Uint8Array.from(atob(padded), (c) => c.charCodeAt(0));
    const parsed: unknown = JSON.parse(new TextDecoder().decode(bytes));
    return typeof parsed === "object" && parsed !== null ? (parsed as Record<string, unknown>) : {};
  } catch {
    return {};
  }
}
