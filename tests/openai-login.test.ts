import { describe, expect, it } from "vitest";
import { loginToOpenAi, logoutFromOpenAi } from "../src/openai/login.js";
import type { OpenAiSession } from "../src/openai/session-file.js";
import { idToken, jwksResponse, memorySessions, PLAN_SCOPES, signedInSession } from "./support/openai.js";
import { fakeClock, jsonResponse, stubHttp } from "./support/stubs.js";

const clock = fakeClock();
const inAnHour = clock.now() / 1000 + 3600;

interface Attempt {
  stored?: OpenAiSession | null;
  claims?: Record<string, unknown>;
  token?: { forged?: boolean; alg?: string };
  scope?: string;
  exchangeFails?: boolean;
  callback?: Record<string, string>;
  whileBrowserIsOpen?: (sessions: ReturnType<typeof memorySessions>) => void;
}

async function attemptLogin(attempt: Attempt = {}) {
  const sessions = memorySessions(attempt.stored ?? null);
  const lines: string[] = [];
  let authorizeUrl = new URL("https://unset.invalid");
  const http = stubHttp((request) => {
    if (request.url.endsWith("/jwks.json")) return jwksResponse();
    const claims = {
      iss: "https://auth.openai.com",
      aud: "oaiapp_1",
      exp: inAnHour,
      nonce: authorizeUrl.searchParams.get("nonce"),
      sub: "user-1",
      email: "owner@example.com",
      ...attempt.claims,
    };
    if (attempt.exchangeFails) return jsonResponse({ error: "invalid_grant" }, 400);
    return jsonResponse({
      access_token: "fresh-access",
      refresh_token: "fresh-refresh",
      id_token: idToken(claims, attempt.token),
      scope: attempt.scope ?? PLAN_SCOPES,
      expires_in: 3600,
    });
  });
  const log = (line: string) => void lines.push(line);
  const result = loginToOpenAi(
    {
      http,
      clock,
      sessions,
      logger: { info: log, warn: log, error: log },
      browser: {
        open: async (url) => {
          authorizeUrl = new URL(url);
          attempt.whileBrowserIsOpen?.(sessions);
          const back = new URL(authorizeUrl.searchParams.get("redirect_uri")!);
          back.search = new URLSearchParams({
            code: "code-1",
            state: authorizeUrl.searchParams.get("state")!,
            client_id: "oaiapp_1",
            ...attempt.callback,
          }).toString();
          await (await fetch(back)).text();
        },
      },
    },
    { timeoutMs: 5_000 },
  );
  const error = await result.then(
    () => null,
    (reason: Error & { code?: string }) => reason,
  );
  return { error, sessions, authorizeUrl, http, lines };
}

describe("ChatGPT sign-in", () => {
  it("R1 registers once and reuses the issued client id", async () => {
    const first = await attemptLogin();
    expect(first.error).toBeNull();
    const params = first.authorizeUrl.searchParams;
    expect(first.authorizeUrl.origin + first.authorizeUrl.pathname).toBe(
      "https://auth.openai.com/api/accounts/authorize",
    );
    expect(params.get("client_id")).toBe("dynamic_agent_client");
    expect(params.get("agent_name_hint")).toBe("llm-proxy");
    expect(params.get("redirect_uri")).toMatch(/^http:\/\/127\.0\.0\.1:\d+\/auth\/callback$/);
    expect(params.get("scope")!.split(" ").sort()).toEqual(PLAN_SCOPES.split(" ").sort());
    expect(params.get("resource")).toBe("https://api.openai.com/v1");
    expect(params.get("code_challenge_method")).toBe("S256");
    const hostId = params.get("ext_agent_host_id")!;
    expect(hostId).toMatch(/^urn:uuid:[0-9a-f-]{36}$/);

    const exchange = new URLSearchParams(await first.http.requests[0]!.text());
    expect(exchange.get("client_id")).toBe("oaiapp_1");
    expect(exchange.get("redirect_uri")).toBe(params.get("redirect_uri"));
    expect(exchange.get("resource")).toBe("https://api.openai.com/v1");

    const second = await attemptLogin({ stored: first.sessions.current });
    expect(second.error).toBeNull();
    expect(second.authorizeUrl.searchParams.get("client_id")).toBe("oaiapp_1");
    expect(second.authorizeUrl.searchParams.has("agent_name_hint")).toBe(false);
    expect(second.authorizeUrl.searchParams.get("ext_agent_host_id")).toBe(hostId);
  });

  it.each<[string, Attempt]>([
    ["signature", { token: { forged: true } }],
    ["algorithm", { token: { alg: "none" } }],
    ["issuer", { claims: { iss: "https://evil.example" } }],
    ["audience", { claims: { aud: "oaiapp_other" } }],
    ["expiry", { claims: { exp: clock.now() / 1000 - 1 } }],
    ["nonce", { claims: { nonce: "other" } }],
    ["account", { claims: { sub: "user-2" } }],
    ["client", { callback: { client_id: "oaiapp_other" } }],
    ["response issuer", { callback: { iss: "https://evil.example" } }],
  ])("R2 rejects a sign-in with a wrong %s", async (_name, attempt) => {
    const stored = signedInSession(clock.now() + 1000);
    const { error, sessions } = await attemptLogin({ stored, ...attempt });
    expect(error?.name).toBe("OAuthError");
    expect(sessions.current).toEqual(stored);
  });

  it("R2 rejects an ID token that fails validation", async () => {
    const { error, sessions } = await attemptLogin({ token: { forged: true } });
    expect(error?.code).toBe("invalid_id_token");
    expect(sessions.current?.tokens).toBeNull();
  });

  it.each<[string, Attempt]>([
    ["code exchange", { exchangeFails: true }],
    ["ID token check", { token: { forged: true } }],
  ])("keeps the issued client id when the %s fails", async (_name, attempt) => {
    const first = await attemptLogin(attempt);
    expect(first.error).not.toBeNull();
    const second = await attemptLogin({ stored: first.sessions.current });
    expect(second.error).toBeNull();
    expect(second.authorizeUrl.searchParams.get("client_id")).toBe("oaiapp_1");
  });

  it("R3 names the missing plan scope", async () => {
    const { error, sessions } = await attemptLogin({ scope: "openid profile email" });
    expect(error?.message).toContain("chatgpt.tokens.use.direct");
    expect(sessions.current?.tokens).toBeNull();
    expect(sessions.current?.clientId).toBe("oaiapp_1");
  });

  it("R3 keeps tokens refreshed while the browser was open", async () => {
    const refreshed = { ...signedInSession(clock.now()).tokens!, refreshToken: "openai-refresh-2" };
    const { sessions } = await attemptLogin({
      stored: signedInSession(clock.now()),
      scope: "openid",
      whileBrowserIsOpen: (store) => {
        store.current = { ...store.current!, tokens: refreshed };
      },
    });
    expect(sessions.current?.tokens).toEqual(refreshed);
  });

  it("R7 revokes on logout and says when it could not", async () => {
    const confirmed = memorySessions(signedInSession(clock.now()));
    const http = stubHttp(() => new Response(null, { status: 200 }));
    expect(await logoutFromOpenAi({ http, sessions: confirmed })).toEqual({ revoked: true });
    const body = new URLSearchParams(await http.requests[0]!.text());
    expect(http.requests[0]!.url).toBe("https://auth.openai.com/api/accounts/oauth/revoke");
    expect(Object.fromEntries(body)).toEqual({
      token: "openai-refresh-1",
      token_type_hint: "refresh_token",
      client_id: "oaiapp_1",
    });
    expect(confirmed.current).toMatchObject({ tokens: null, clientId: "oaiapp_1", hostId: "urn:uuid:host-1" });

    const rejected = memorySessions(signedInSession(clock.now()));
    const refusing = stubHttp(() => new Response(null, { status: 400 }));
    expect(await logoutFromOpenAi({ http: refusing, sessions: rejected })).toEqual({ revoked: false });
    expect(rejected.current?.tokens).toBeNull();

    const unconfirmed = memorySessions(signedInSession(clock.now()));
    const offline = stubHttp(() => {
      throw new TypeError("fetch failed");
    });
    expect(await logoutFromOpenAi({ http: offline, sessions: unconfirmed })).toEqual({ revoked: false });
    expect(unconfirmed.current?.tokens).toBeNull();
  });
});
