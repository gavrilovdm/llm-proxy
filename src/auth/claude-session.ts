import { OAuthError } from "../errors.js";
import type { Config, ConfigStore, TokenProvider } from "../ports.js";

export class ClaudeSession implements TokenProvider {
  private provider: Promise<TokenProvider | null> | null = null;

  constructor(
    private readonly configs: Pick<ConfigStore, "load">,
    private readonly createProvider: (oauth: Config["oauth"], clientId: string) => Promise<TokenProvider>,
  ) {}

  async getAccessToken(): Promise<string> {
    const provider = await this.connect();
    if (!provider) {
      throw new OAuthError(
        "Not signed in to Claude. Run `llm-proxy import-claude-code` or `llm-proxy login`.",
        "login_required",
      );
    }
    return provider.getAccessToken();
  }

  async connect(): Promise<TokenProvider | null> {
    const attempt = (this.provider ??= this.create());
    try {
      const provider = await attempt;
      if (!provider) this.forget(attempt);
      return provider;
    } catch (error) {
      this.forget(attempt);
      throw error;
    }
  }

  private async create(): Promise<TokenProvider | null> {
    const { oauth } = await this.configs.load();
    return oauth.clientId ? this.createProvider(oauth, oauth.clientId) : null;
  }

  private forget(attempt: Promise<TokenProvider | null>): void {
    if (this.provider === attempt) this.provider = null;
  }
}
