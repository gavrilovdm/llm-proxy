import { startLoopbackReceiver } from "../auth/loopback.js";
import { buildAuthorizationUrl } from "../auth/oauth.js";
import { generatePkcePair, generateState } from "../auth/pkce.js";
import { OAuthError } from "../errors.js";
import type { Browser, Clock, HttpClient, Logger } from "../ports.js";
import { OPENAI_API_URL, OPENAI_AUTHORIZE_URL, OPENAI_ISSUER, OPENAI_REVOKE_URL } from "./endpoints.js";
import { validateIdToken } from "./id-token.js";
import { requestOpenAiTokens } from "./oauth.js";
import { newOpenAiSession, type OpenAiSession, type OpenAiSessionStore } from "./session-file.js";

export const PLAN_SCOPE = "chatgpt.tokens.use.direct";
const SCOPES = `openid profile email offline_access resource.invoke ${PLAN_SCOPE}`;
const REGISTRATION_CLIENT_ID = "dynamic_agent_client";
const APP_NAME = "llm-proxy";
const CALLBACK_PATH = "/auth/callback";
const REVOKE_ATTEMPTS = 3;

export interface OpenAiLoginDeps {
  http: HttpClient;
  clock: Clock;
  browser: Browser;
  logger: Logger;
  sessions: OpenAiSessionStore;
}

export async function loginToOpenAi(
  deps: OpenAiLoginDeps,
  options: { port?: number; timeoutMs?: number } = {},
): Promise<OpenAiSession> {
  const known = await loadOrCreateSession(deps.sessions);
  const state = generateState();
  const nonce = generateState();
  const pkce = generatePkcePair();
  const receiver = await startLoopbackReceiver({
    ...options,
    expectedState: state,
    callbackPath: CALLBACK_PATH,
    redirectHost: "127.0.0.1",
  });

  try {
    const url = buildAuthorizationUrl({
      authorizationEndpoint: OPENAI_AUTHORIZE_URL,
      clientId: known.clientId ?? REGISTRATION_CLIENT_ID,
      redirectUri: receiver.redirectUri,
      scope: SCOPES,
      state,
      codeChallenge: pkce.challenge,
      extraParams: {
        nonce,
        resource: OPENAI_API_URL,
        ext_agent_host_id: known.hostId,
        ...(known.clientId ? {} : { agent_name_hint: APP_NAME }),
        ...(known.clientId && known.account?.email ? { login_hint: known.account.email } : {}),
      },
    });
    deps.logger.info("Opening your browser to sign in with ChatGPT…");
    deps.logger.info(`If it does not open, visit:\n  ${url}`);
    await deps.browser.open(url).catch(() => deps.logger.warn("Could not open a browser automatically."));

    const callback = await receiver.waitForCallback();
    const clientId = issuedClientId(callback, known);
    const grant = await requestOpenAiTokens(
      {
        grant_type: "authorization_code",
        client_id: clientId,
        code: callback.get("code")!,
        code_verifier: pkce.verifier,
        redirect_uri: receiver.redirectUri,
      },
      deps.http,
      deps.clock,
    );
    if (!grant.idToken) throw new OAuthError("OpenAI returned no ID token.", "invalid_id_token");
    const account = await validateIdToken(grant.idToken, { clientId, nonce }, deps.http, deps.clock);
    if (known.account && known.account.subject !== account.subject) {
      throw new OAuthError(
        "You signed in with a different ChatGPT account. To switch accounts, run `llm-proxy openai logout`, delete openai.json from the config directory, and sign in again.",
        "account_mismatch",
      );
    }
    const scopes = grant.scopes ?? [];
    if (!scopes.includes(PLAN_SCOPE)) {
      await deps.sessions.save({ ...known, clientId, account });
      throw new OAuthError(
        `ChatGPT plan usage was not allowed (missing permission ${PLAN_SCOPE}). Sign in again and allow it.`,
        "plan_scope_missing",
      );
    }

    const session: OpenAiSession = {
      hostId: known.hostId,
      clientId,
      account,
      tokens: {
        accessToken: grant.accessToken,
        refreshToken: grant.refreshToken,
        scopes,
        expiresAt: grant.expiresAt,
      },
    };
    await deps.sessions.save(session);
    return session;
  } finally {
    await receiver.close();
  }
}

export async function logoutFromOpenAi(
  deps: Pick<OpenAiLoginDeps, "http" | "sessions">,
): Promise<{ revoked: boolean }> {
  const session = await deps.sessions.load();
  if (!session?.tokens) return { revoked: true };
  await deps.sessions.save({ ...session, tokens: null });
  const { refreshToken } = session.tokens;
  if (!refreshToken || !session.clientId) return { revoked: false };
  return { revoked: await revoke(refreshToken, session.clientId, deps.http) };
}

async function loadOrCreateSession(sessions: OpenAiSessionStore): Promise<OpenAiSession> {
  const existing = await sessions.load();
  if (existing) return existing;
  const created = newOpenAiSession();
  await sessions.save(created);
  return created;
}

function issuedClientId(callback: URLSearchParams, known: OpenAiSession): string {
  const issuer = callback.get("iss");
  if (issuer !== null && issuer !== OPENAI_ISSUER) {
    throw new OAuthError("The sign-in response came from an unexpected issuer.", "issuer_mismatch");
  }
  const returned = callback.get("client_id");
  if (known.clientId && returned && returned !== known.clientId) {
    throw new OAuthError("OpenAI answered for a different app registration.", "client_mismatch");
  }
  const clientId = known.clientId ?? returned;
  if (!clientId || clientId === REGISTRATION_CLIENT_ID) {
    throw new OAuthError("OpenAI did not register the app: the response has no client id.", "registration_incomplete");
  }
  return clientId;
}

async function revoke(refreshToken: string, clientId: string, http: HttpClient): Promise<boolean> {
  for (let attempt = 0; attempt < REVOKE_ATTEMPTS; attempt++) {
    const status = await http
      .send(
        new Request(OPENAI_REVOKE_URL, {
          method: "POST",
          headers: { "content-type": "application/x-www-form-urlencoded" },
          body: new URLSearchParams({
            token: refreshToken,
            token_type_hint: "refresh_token",
            client_id: clientId,
          }).toString(),
        }),
      )
      .then((response) => response.status)
      .catch(() => null);
    if (status === 200) return true;
    if (status !== null && status < 500) return false;
  }
  return false;
}
