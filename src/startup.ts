import { OAuthError } from "./errors.js";
import type { TokenProvider } from "./ports.js";

export interface Subscriptions {
  claude: boolean;
  openai: boolean;
}

export async function requireSession(tokens: { claude: TokenProvider; openai: TokenProvider }): Promise<Subscriptions> {
  const [claude, openai] = await Promise.all([hasSession(tokens.claude), hasSession(tokens.openai)]);
  if (!claude && !openai) {
    throw new OAuthError(
      "Not logged in. Run `llm-proxy import-claude-code` for Claude or `llm-proxy openai login` for ChatGPT.",
      "login_required",
    );
  }
  return { claude, openai };
}

async function hasSession(tokens: TokenProvider): Promise<boolean> {
  try {
    await tokens.getAccessToken();
    return true;
  } catch (error) {
    return !(error instanceof OAuthError && error.code === "login_required");
  }
}
