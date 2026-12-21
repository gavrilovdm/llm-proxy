import { OAuthError } from "../errors.js";
import type { Clock, HttpClient } from "../ports.js";
import { OPENAI_API_URL, OPENAI_TOKEN_URL } from "./endpoints.js";

const DEFAULT_LIFETIME_SECONDS = 3600;

export interface OpenAiTokenGrant {
  accessToken: string;
  refreshToken: string | null;
  idToken: string | null;
  scopes: string[] | null;
  expiresAt: number;
}

interface TokenPayload {
  access_token?: string;
  refresh_token?: string;
  id_token?: string;
  scope?: string;
  expires_in?: number;
  error?: string | { code?: string; message?: string };
  error_description?: string;
}

export async function requestOpenAiTokens(
  grant: Record<string, string>,
  http: HttpClient,
  clock: Clock,
): Promise<OpenAiTokenGrant> {
  const response = await http.send(
    new Request(OPENAI_TOKEN_URL, {
      method: "POST",
      headers: { "content-type": "application/x-www-form-urlencoded", accept: "application/json" },
      body: new URLSearchParams({ ...grant, resource: OPENAI_API_URL }).toString(),
    }),
  );
  const payload = (await response.json().catch(() => ({}))) as TokenPayload;

  if (!response.ok || payload.error) {
    const code = typeof payload.error === "object" ? payload.error.code : payload.error;
    throw new OAuthError(
      `OpenAI refused the token request (HTTP ${response.status}${code ? `, ${code}` : ""}).`,
      code ?? `http_${response.status}`,
    );
  }
  if (!payload.access_token) {
    throw new OAuthError("OpenAI's token response has no access token.", "invalid_token_response");
  }
  return {
    accessToken: payload.access_token,
    refreshToken: payload.refresh_token ?? null,
    idToken: payload.id_token ?? null,
    scopes: payload.scope?.split(" ").filter(Boolean) ?? null,
    expiresAt: clock.now() + (payload.expires_in ?? DEFAULT_LIFETIME_SECONDS) * 1000,
  };
}
