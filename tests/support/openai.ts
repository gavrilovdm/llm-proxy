import { generateKeyPairSync, sign } from "node:crypto";
import type { OpenAiSession, OpenAiSessionStore } from "../../src/openai/session-file.js";
import { jsonResponse } from "./stubs.js";

const signingKeys = generateKeyPairSync("rsa", { modulusLength: 2048 });
const strangerKeys = generateKeyPairSync("rsa", { modulusLength: 2048 });

export const PLAN_SCOPES = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct";

export function jwksResponse(): Response {
  return jsonResponse({ keys: [{ ...signingKeys.publicKey.export({ format: "jwk" }), kid: "k1", alg: "RS256" }] });
}

export function idToken(claims: Record<string, unknown>, options: { forged?: boolean; alg?: string } = {}): string {
  const encode = (value: unknown) => Buffer.from(JSON.stringify(value)).toString("base64url");
  const body = `${encode({ alg: options.alg ?? "RS256", kid: "k1" })}.${encode(claims)}`;
  const key = options.forged ? strangerKeys.privateKey : signingKeys.privateKey;
  return `${body}.${sign("RSA-SHA256", Buffer.from(body), key).toString("base64url")}`;
}

export function memorySessions(
  initial: OpenAiSession | null = null,
): OpenAiSessionStore & { current: OpenAiSession | null } {
  return {
    current: initial,
    async load() {
      return this.current ? structuredClone(this.current) : null;
    },
    async save(session) {
      this.current = structuredClone(session);
    },
  };
}

export function signedInSession(expiresAt: number, overrides: Partial<OpenAiSession> = {}): OpenAiSession {
  return {
    hostId: "urn:uuid:host-1",
    clientId: "oaiapp_1",
    account: { subject: "user-1", email: "owner@example.com" },
    tokens: {
      accessToken: "openai-access-1",
      refreshToken: "openai-refresh-1",
      scopes: PLAN_SCOPES.split(" "),
      expiresAt,
    },
    ...overrides,
  };
}
