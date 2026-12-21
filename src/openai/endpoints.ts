export const OPENAI_ISSUER = "https://auth.openai.com";
export const OPENAI_AUTHORIZE_URL = `${OPENAI_ISSUER}/api/accounts/authorize`;
export const OPENAI_TOKEN_URL = `${OPENAI_ISSUER}/api/accounts/oauth/token`;
export const OPENAI_REVOKE_URL = `${OPENAI_ISSUER}/api/accounts/oauth/revoke`;
export const OPENAI_JWKS_URL = `${OPENAI_ISSUER}/.well-known/jwks.json`;

export const OPENAI_API_URL = "https://api.openai.com/v1";
export const CHATGPT_USAGE_URL = "https://chatgpt.com/settings/usage";
export const OPENAI_LOGIN_COMMAND = "llm-proxy openai login";
