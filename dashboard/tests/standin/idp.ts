import {
  createHash,
  createPublicKey,
  generateKeyPairSync,
  randomBytes,
  sign,
  verify,
} from "node:crypto";
import type { IncomingMessage, ServerResponse } from "node:http";

export const CLIENT_ID = "dashboard-client-123";
export const EMAIL = "owner@example.com";
export const SUB = "11111111-2222-3333-4444-555555555555";
const KID = "standin-key-1";
const { privateKey, publicKey } = generateKeyPairSync("rsa", { modulusLength: 2048 });

const b64 = (data: Buffer | string): string => Buffer.from(data).toString("base64url");

export function signJwt(claims: Record<string, unknown>): string {
  const head = b64(JSON.stringify({ alg: "RS256", kid: KID, typ: "JWT" }));
  const body = b64(JSON.stringify(claims));
  const signature = sign("RSA-SHA256", Buffer.from(`${head}.${body}`), privateKey);
  return `${head}.${body}.${b64(signature)}`;
}

export type Verified = { ok: true; scope: string[] } | { ok: false };

export function verifyAccess(token: string, issuer: string, now: number): Verified {
  const [head, body, signature] = token.split(".");
  if (head === undefined || body === undefined || signature === undefined) return { ok: false };
  try {
    const signed = Buffer.from(`${head}.${body}`);
    if (!verify("RSA-SHA256", signed, publicKey, Buffer.from(signature, "base64url"))) {
      return { ok: false };
    }
    const claims = JSON.parse(Buffer.from(body, "base64url").toString("utf8")) as Record<
      string,
      unknown
    >;
    if (claims["iss"] !== issuer || claims["token_use"] !== "access") return { ok: false };
    if (typeof claims["exp"] !== "number" || claims["exp"] * 1000 <= now) return { ok: false };
    if (claims["client_id"] !== CLIENT_ID) return { ok: false };
    return { ok: true, scope: String(claims["scope"]).split(" ") };
  } catch {
    return { ok: false };
  }
}

interface Code {
  challenge: string;
  nonce: string;
  redirect: string;
  scope: string;
}

export interface IdpState {
  expiresIn: number;
  authorize: "approve" | "deny";
  tokenRequests: { grant: string; at: number }[];
  revoked: string[];
  logouts: string[];
}

export class Idp {
  readonly state: IdpState = {
    expiresIn: 3600,
    authorize: "approve",
    tokenRequests: [],
    revoked: [],
    logouts: [],
  };
  private readonly codes = new Map<string, Code>();
  private readonly refresh = new Map<string, { scope: string }>();
  private readonly origin: string;
  private readonly dashboard: string;
  readonly issuer: string;

  constructor(origin: string, dashboard: string) {
    this.origin = origin;
    this.dashboard = dashboard;
    this.issuer = origin;
  }

  private tokens(
    scope: string,
    nonce: string | null,
    withRefresh: boolean,
  ): Record<string, unknown> {
    const iat = Math.floor(Date.now() / 1000);
    const exp = iat + this.state.expiresIn;
    const access = signJwt({
      sub: SUB,
      iss: this.issuer,
      client_id: CLIENT_ID,
      token_use: "access",
      scope,
      iat,
      exp,
      jti: randomBytes(8).toString("hex"),
    });
    const id = signJwt({
      sub: SUB,
      iss: this.issuer,
      aud: CLIENT_ID,
      token_use: "id",
      email: EMAIL,
      iat,
      exp,
      ...(nonce === null ? {} : { nonce }),
    });
    const out: Record<string, unknown> = {
      access_token: access,
      id_token: id,
      expires_in: this.state.expiresIn,
      token_type: "Bearer",
    };
    if (withRefresh) {
      const token = randomBytes(24).toString("hex");
      this.refresh.set(token, { scope });
      out["refresh_token"] = token;
    }
    return out;
  }

  private cors(res: ServerResponse): void {
    res.setHeader("Access-Control-Allow-Origin", this.dashboard);
    res.setHeader("Access-Control-Allow-Headers", "content-type");
    res.setHeader("Access-Control-Allow-Methods", "POST, OPTIONS");
  }

  private json(res: ServerResponse, status: number, body: unknown): void {
    res.writeHead(status, { "Content-Type": "application/json", "Cache-Control": "no-store" });
    res.end(JSON.stringify(body));
  }

  async handle(req: IncomingMessage, res: ServerResponse, body: string): Promise<boolean> {
    const url = new URL(req.url ?? "/", this.origin);
    this.cors(res);
    if (req.method === "OPTIONS") {
      res.writeHead(204);
      res.end();
      return true;
    }
    if (url.pathname === "/oauth2/authorize") {
      this.authorizeRoute(url, res);
      return true;
    }
    if (url.pathname === "/oauth2/token" && req.method === "POST") {
      this.tokenRoute(new URLSearchParams(body), res);
      return true;
    }
    if (url.pathname === "/logout") {
      const back = url.searchParams.get("logout_uri") ?? "";
      if (url.searchParams.get("client_id") !== CLIENT_ID || back !== `${this.dashboard}/`) {
        res.writeHead(400);
        res.end("logout_mismatch");
        return true;
      }
      this.state.logouts.push(back);
      res.writeHead(302, { Location: back });
      res.end();
      return true;
    }
    if (url.pathname === "/oauth2/revoke" && req.method === "POST") {
      const token = new URLSearchParams(body).get("token") ?? "";
      this.refresh.delete(token);
      this.state.revoked.push(token);
      res.writeHead(200);
      res.end();
      return true;
    }
    if (url.pathname === "/.well-known/jwks.json") {
      const jwk = createPublicKey(publicKey).export({ format: "jwk" });
      this.json(res, 200, { keys: [{ ...jwk, kid: KID, alg: "RS256", use: "sig" }] });
      return true;
    }
    return false;
  }

  private authorizeRoute(url: URL, res: ServerResponse): void {
    const q = url.searchParams;
    const redirect = q.get("redirect_uri") ?? "";
    const state = q.get("state") ?? "";
    if (q.get("client_id") !== CLIENT_ID || redirect !== `${this.dashboard}/`) {
      res.writeHead(400);
      res.end("redirect_mismatch");
      return;
    }
    const back = new URL(redirect);
    if (this.state.authorize === "deny") {
      back.searchParams.set("error", "access_denied");
      back.searchParams.set("error_description", "The owner denied access.");
      back.searchParams.set("state", state);
    } else if (
      q.get("response_type") !== "code" ||
      q.get("code_challenge_method") !== "S256" ||
      !q.get("code_challenge")
    ) {
      back.searchParams.set("error", "invalid_request");
      back.searchParams.set("state", state);
    } else {
      const code = randomBytes(16).toString("hex");
      this.codes.set(code, {
        challenge: q.get("code_challenge") ?? "",
        nonce: q.get("nonce") ?? "",
        redirect,
        scope: q.get("scope") ?? "",
      });
      back.searchParams.set("code", code);
      back.searchParams.set("state", state);
    }
    res.writeHead(302, { Location: back.href });
    res.end();
  }

  private tokenRoute(form: URLSearchParams, res: ServerResponse): void {
    const grant = form.get("grant_type") ?? "";
    this.state.tokenRequests.push({ grant, at: Date.now() });
    const reject = (): void => this.json(res, 400, { error: "invalid_grant" });
    if (form.get("client_id") !== CLIENT_ID)
      return this.json(res, 400, { error: "invalid_client" });
    if (grant === "authorization_code") {
      const code = this.codes.get(form.get("code") ?? "");
      this.codes.delete(form.get("code") ?? "");
      const verifier = form.get("code_verifier") ?? "";
      const challenge = createHash("sha256").update(verifier).digest("base64url");
      if (!code || code.redirect !== form.get("redirect_uri") || code.challenge !== challenge)
        return reject();
      return this.json(res, 200, this.tokens(code.scope, code.nonce, true));
    }
    if (grant === "refresh_token") {
      const held = this.refresh.get(form.get("refresh_token") ?? "");
      if (!held) return reject();
      return this.json(res, 200, this.tokens(held.scope, null, false));
    }
    this.json(res, 400, { error: "unsupported_grant_type" });
  }
}
