import { createPublicKey, verify, type JsonWebKey } from "node:crypto";
import { OAuthError } from "../errors.js";
import type { Clock, HttpClient } from "../ports.js";
import { OPENAI_ISSUER, OPENAI_JWKS_URL } from "./endpoints.js";
import { AUTH_TIMEOUT_MS } from "./oauth.js";
import type { OpenAiAccount } from "./session-file.js";

type Jwk = JsonWebKey & { kid?: string };

interface IdTokenClaims {
  iss?: string;
  aud?: string | string[];
  exp?: number;
  nonce?: string;
  sub?: string;
  email?: string;
}

export async function validateIdToken(
  idToken: string,
  expected: { clientId: string; nonce: string },
  http: HttpClient,
  clock: Clock,
): Promise<OpenAiAccount> {
  const [header, payload, signature, extra] = idToken.split(".");
  if (!header || !payload || !signature || extra !== undefined) throw invalid("it is not a signed JWT");

  const { alg, kid } = decode<{ alg?: string; kid?: string }>(header);
  if (alg !== "RS256") throw invalid("unexpected signing algorithm");

  const key = (await fetchKeys(http)).find((candidate) => candidate.kid === kid);
  if (!key) throw invalid("unknown signing key");
  const signed = verify(
    "RSA-SHA256",
    Buffer.from(`${header}.${payload}`),
    createPublicKey({ key, format: "jwk" }),
    Buffer.from(signature, "base64url"),
  );
  if (!signed) throw invalid("the signature does not match");

  const claims = decode<IdTokenClaims>(payload);
  if (claims.iss !== OPENAI_ISSUER) throw invalid("unexpected issuer");
  if (![claims.aud].flat().includes(expected.clientId)) throw invalid("issued for another client");
  if (typeof claims.exp !== "number" || claims.exp * 1000 <= clock.now()) throw invalid("it has expired");
  if (claims.nonce !== expected.nonce) throw invalid("unexpected nonce");
  if (!claims.sub) throw invalid("it names no account");
  return { subject: claims.sub, email: claims.email ?? null };
}

async function fetchKeys(http: HttpClient): Promise<Jwk[]> {
  const response = await http.send(new Request(OPENAI_JWKS_URL, {
      headers: { accept: "application/json" },
      signal: AbortSignal.timeout(AUTH_TIMEOUT_MS),
    }));
  if (!response.ok) {
    throw new OAuthError(`Could not load OpenAI's signing keys (HTTP ${response.status}).`, "jwks_unavailable");
  }
  return ((await response.json()) as { keys?: Jwk[] }).keys ?? [];
}

function decode<T>(part: string): T {
  try {
    return JSON.parse(Buffer.from(part, "base64url").toString("utf8")) as T;
  } catch {
    throw invalid("it cannot be decoded");
  }
}

function invalid(reason: string): OAuthError {
  return new OAuthError(`OpenAI's ID token was rejected: ${reason}.`, "invalid_id_token");
}
