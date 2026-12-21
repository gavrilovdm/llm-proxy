import type { OpenAiSession } from "./openai/session-file.js";
import type { Config, Credentials } from "./ports.js";
import { VERSION } from "./version.js";

export function statusReport(state: {
  configDir: string;
  config: Config;
  claude: Credentials | null;
  openai: OpenAiSession | null;
}) {
  const { config, claude } = state;
  const openAiTokens = state.openai?.tokens ?? null;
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
    port: config.port,
    upstream: config.upstream,
  };
}
