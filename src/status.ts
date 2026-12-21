import { OAuthError } from "./errors.js";
import type { OpenAiSession, OpenAiSessionStore } from "./openai/session-file.js";
import type { Config, Credentials } from "./ports.js";
import { VERSION } from "./version.js";

export interface OpenAiSessionState {
  session: OpenAiSession | null;
  problem: string | null;
}

export async function readOpenAiSession(sessions: Pick<OpenAiSessionStore, "load">): Promise<OpenAiSessionState> {
  try {
    return { session: await sessions.load(), problem: null };
  } catch (error) {
    if (!(error instanceof OAuthError)) throw error;
    return { session: null, problem: error.message };
  }
}

export function statusReport(state: {
  configDir: string;
  config: Config;
  claude: Credentials | null;
  openai: OpenAiSessionState;
}) {
  const { config, claude } = state;
  const openAiTokens = state.openai.session?.tokens ?? null;
  return {
    version: VERSION,
    configDir: state.configDir,
    clientIdConfigured: config.oauth.clientId !== null,
    clientSecretConfigured: config.oauth.clientSecret !== null,
    authorizationEndpoint: config.oauth.authorizationEndpoint,
    tokenEndpoint: config.oauth.tokenEndpoint,
    redirectUri: config.oauth.redirectUri,
    scope: config.oauth.scope,
    tokenRequestFormat: config.oauth.tokenRequestFormat,
    authParams: config.oauth.authParams,
    proxyKeyConfigured: config.proxyKeyHash !== null,
    loggedIn: claude !== null,
    accessTokenExpiresAt: claude ? new Date(claude.expiresAt).toISOString() : null,
    openaiLoggedIn: openAiTokens !== null,
    openaiAccessTokenExpiresAt: openAiTokens ? new Date(openAiTokens.expiresAt).toISOString() : null,
    openaiSessionProblem: state.openai.problem,
    port: config.port,
    upstream: config.upstream,
  };
}
