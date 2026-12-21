import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { expect, it } from "vitest";
import { FileConfigStore } from "../src/config.js";
import { statusReport } from "../src/status.js";
import { signedInSession } from "./support/openai.js";

it("R9 reports both subscriptions", async () => {
  const configDir = await mkdtemp(join(tmpdir(), "llm-proxy-status-"));
  const config = await new FileConfigStore(configDir).load();
  await rm(configDir, { recursive: true, force: true });
  const claude = { accessToken: "claude-secret", refreshToken: null, expiresAt: 1_700_000_000_000 };

  const both = statusReport({ configDir, config, claude, openai: signedInSession(1_700_000_100_000) });
  expect(both).toMatchObject({
    loggedIn: true,
    accessTokenExpiresAt: "2023-11-14T22:13:20.000Z",
    openaiLoggedIn: true,
    openaiAccessTokenExpiresAt: "2023-11-14T22:15:00.000Z",
  });
  expect(JSON.stringify(both)).not.toMatch(/claude-secret|openai-access|openai-refresh/);

  const signedOut = signedInSession(0, { tokens: null });
  expect(statusReport({ configDir, config, claude: null, openai: signedOut })).toMatchObject({
    loggedIn: false,
    accessTokenExpiresAt: null,
    openaiLoggedIn: false,
    openaiAccessTokenExpiresAt: null,
  });
  expect(Object.keys(both)).toEqual(
    expect.arrayContaining([
      "version", "configDir", "clientIdConfigured", "clientSecretConfigured", "authorizationEndpoint",
      "tokenEndpoint", "redirectUri", "scope", "tokenRequestFormat", "authParams", "proxyKeyConfigured",
      "loggedIn", "accessTokenExpiresAt", "port", "upstream",
    ]),
  );
});
