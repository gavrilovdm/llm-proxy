import { EXPIRY_SKEW_MS } from "../auth/token-provider.js";
import { OAuthError } from "../errors.js";
import type { Clock, HttpClient, TokenProvider } from "../ports.js";
import { OPENAI_LOGIN_COMMAND } from "./endpoints.js";
import { requestOpenAiTokens, revokeOpenAiToken } from "./oauth.js";
import type { OpenAiSession, OpenAiSessionStore } from "./session-file.js";

const TERMINAL_REFRESH_ERRORS = new Set([
  "invalid_grant",
  "invalid_refresh_token",
  "token_expired",
  "refresh_token_expired",
  "refresh_token_invalidated",
  "refresh_token_reused",
]);

export class OpenAiTokenProvider implements TokenProvider {
  private inFlight: Promise<string> | null = null;

  constructor(
    private readonly deps: { sessions: OpenAiSessionStore; http: HttpClient; clock: Clock },
  ) {}

  async getAccessToken(): Promise<string> {
    const session = await this.deps.sessions.load();
    if (!session?.tokens || !session.clientId) {
      throw loginRequired("Not signed in to ChatGPT.");
    }
    if (session.tokens.expiresAt - EXPIRY_SKEW_MS > this.deps.clock.now()) {
      return session.tokens.accessToken;
    }
    this.inFlight ??= this.refresh().finally(() => {
      this.inFlight = null;
    });
    return this.inFlight;
  }

  private async refresh(): Promise<string> {
    const session = await this.deps.sessions.load();
    const tokens = session?.tokens;
    if (!tokens || !session.clientId) throw loginRequired("Not signed in to ChatGPT.");
    if (tokens.expiresAt - EXPIRY_SKEW_MS > this.deps.clock.now()) return tokens.accessToken;
    if (!tokens.refreshToken) throw loginRequired("The ChatGPT session has expired.");

    try {
      const grant = await requestOpenAiTokens(
        { grant_type: "refresh_token", client_id: session.clientId, refresh_token: tokens.refreshToken },
        this.deps.http,
        this.deps.clock,
      );
      const refreshToken = grant.refreshToken ?? tokens.refreshToken;
      const current = await this.replaceTokens(tokens.refreshToken, {
        accessToken: grant.accessToken,
        refreshToken,
        scopes: grant.scopes ?? tokens.scopes,
        expiresAt: grant.expiresAt,
      });
      if (current) return current.accessToken;
      await revokeOpenAiToken(refreshToken, session.clientId, this.deps.http);
      throw loginRequired("Signed out of ChatGPT.");
    } catch (error) {
      if (!(error instanceof OAuthError) || !TERMINAL_REFRESH_ERRORS.has(error.code)) throw error;
      await this.replaceTokens(tokens.refreshToken, null);
      throw loginRequired("The ChatGPT session has expired or was disconnected.");
    }
  }

  private async replaceTokens(usedRefreshToken: string, tokens: OpenAiSession["tokens"]): Promise<OpenAiSession["tokens"]> {
    const latest = await this.deps.sessions.load();
    if (latest?.tokens?.refreshToken !== usedRefreshToken) return latest?.tokens ?? null;
    await this.deps.sessions.save({ ...latest, tokens });
    return tokens;
  }
}

function loginRequired(reason: string): OAuthError {
  return new OAuthError(`${reason} Run \`${OPENAI_LOGIN_COMMAND}\`.`, "login_required");
}
