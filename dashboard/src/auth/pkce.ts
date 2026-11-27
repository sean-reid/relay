export function randomToken(bytes = 32): string {
  return base64Url(crypto.getRandomValues(new Uint8Array(bytes)));
}

export function base64Url(data: Uint8Array): string {
  let binary = "";
  for (const byte of data) binary += String.fromCharCode(byte);
  return btoa(binary).replaceAll("+", "-").replaceAll("/", "_").replaceAll("=", "");
}

export async function challengeFor(verifier: string): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(verifier));
  return base64Url(new Uint8Array(digest));
}

export interface Pending {
  state: string;
  verifier: string;
  nonce: string;
  returnTo: string;
}

export interface Authorization {
  url: string;
  pending: Pending;
}

export async function beginAuthorization(
  authUrl: string,
  clientId: string,
  scopes: string,
  redirectUri: string,
  returnTo: string,
): Promise<Authorization> {
  const pending: Pending = {
    state: randomToken(),
    verifier: randomToken(48),
    nonce: randomToken(),
    returnTo,
  };
  const query = new URLSearchParams({
    response_type: "code",
    client_id: clientId,
    redirect_uri: redirectUri,
    scope: scopes,
    state: pending.state,
    nonce: pending.nonce,
    code_challenge: await challengeFor(pending.verifier),
    code_challenge_method: "S256",
  });
  return { url: `${authUrl}/oauth2/authorize?${query.toString()}`, pending };
}

export type CallbackResult =
  { kind: "none" } | { kind: "code"; code: string } | { kind: "error"; message: string };

export function readCallback(search: string, pending: Pending | null): CallbackResult {
  const params = new URLSearchParams(search);
  const code = params.get("code");
  const error = params.get("error");
  if (code === null && error === null) return { kind: "none" };
  if (pending === null || params.get("state") !== pending.state) {
    return {
      kind: "error",
      message: "The sign-in response did not match a sign-in this browser started.",
    };
  }
  if (error !== null) {
    return { kind: "error", message: params.get("error_description") ?? error };
  }
  return code === null ? { kind: "none" } : { kind: "code", code };
}
