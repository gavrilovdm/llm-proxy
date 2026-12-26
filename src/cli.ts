#!/usr/bin/env node
import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { Command } from "commander";
import { ConfigError, OAuthError } from "./errors.js";
import {
  applyClaudeCodePreset,
  FileConfigStore,
} from "./config.js";
import { generateProxyKey, hashProxyKey } from "./keys.js";
import { loadClaudeCodeCredentialsFromKeychain } from "./auth/claude-code.js";
import { ClaudeSession } from "./auth/claude-session.js";
import { FileCredentialStore } from "./auth/credentials.js";
import { login, logout } from "./auth/login.js";
import { resolveEndpoints } from "./auth/oauth.js";
import {
  RefreshingTokenProvider,
  systemClock,
} from "./auth/token-provider.js";
import { startProxyServer } from "./proxy/server.js";
import { startTelemetry } from "./telemetry-sdk.js";
import { FileUsageStore } from "./dashboard/usage-file.js";
import {
  consoleLogger,
  fetchHttpClient,
  systemBrowser,
  systemPrompt,
} from "./adapters.js";
import type { Config, Credentials, TokenProvider } from "./ports.js";
import { INSTALL_DIR, VERSION } from "./version.js";
import * as service from "./service/launchd.js";
import { updateCheckout } from "./service/update.js";
import { buildReport } from "./report/report.js";
import { resolveBaseDir } from "./home.js";
import { CHATGPT_USAGE_URL } from "./openai/endpoints.js";
import { loginToOpenAi, logoutFromOpenAi } from "./openai/login.js";
import { FileOpenAiSessionStore } from "./openai/session-file.js";
import { OpenAiTokenProvider } from "./openai/token-provider.js";
import { requireSession } from "./startup.js";
import { loadRouterConfig } from "./router/profiles.js";
import { readOpenAiSession, statusReport } from "./status.js";

/**
 * Command line entry point.
 *
 * Every command follows the same shape: load config, do one thing, exit with a
 * message a user can act on. All diagnostics go to stderr; stdout carries only
 * values meant to be piped (the proxy key, `status --json`).
 */

const BASE_DIR = resolveBaseDir(process.env);

const configStore = new FileConfigStore(BASE_DIR);
const credentialStore = new FileCredentialStore(BASE_DIR);

const openAiSessions = new FileOpenAiSessionStore(BASE_DIR);

const program = new Command();

program
  .name("llm-proxy")
  .description(
    "Local proxy to Claude and ChatGPT models backed by your subscriptions.",
  )
  .version(VERSION);

program
  .command("login")
  .description("Sign in to the configured OAuth provider in a browser.")
  .option("--port <number>", "fixed loopback port for the redirect URI", toPort)
  .option("--timeout <seconds>", "how long to wait for the browser", toPositive)
  .action(async (options: { port?: number; timeout?: number }) => {
    const config = await configStore.load();
    const credentials = await login(
      config,
      {
        http: fetchHttpClient,
        clock: systemClock,
        browser: systemBrowser,
        prompt: systemPrompt,
        logger: consoleLogger,
        credentials: credentialStore,
      },
      {
        ...(options.port !== undefined ? { port: options.port } : {}),
        ...(options.timeout !== undefined
          ? { timeoutMs: options.timeout * 1000 }
          : {}),
      },
    );
    consoleLogger.info(
      `Signed in. Session expires ${new Date(credentials.expiresAt).toLocaleString()}.`,
    );
    if (!credentials.refreshToken) {
      consoleLogger.warn(
        "The provider returned no refresh token. The proxy will require another browser login when this access token expires.",
      );
    }
  });

program
  .command("logout")
  .description("Delete the stored OAuth session from this machine.")
  .action(async () => {
    await logout(credentialStore);
    consoleLogger.info("Stored credentials deleted.");
  });

program
  .command("configure")
  .description("Write a provider preset to the local config.")
  .argument("<provider>", "currently supported: claude-code")
  .option("--manual", "use Claude's copy/paste code flow instead of localhost callback")
  .action(async (provider: string, options: { manual?: boolean }) => {
    if (provider !== "claude-code") {
      throw new ConfigError(
        `Unknown provider preset "${provider}". Use "claude-code".`,
        "oauth",
        "—",
      );
    }

    const config = await configStore.load();
    await configStore.save(
      applyClaudeCodePreset(config, { manual: options.manual ?? false }),
    );
    consoleLogger.info(
      `Claude Code OAuth preset written to ${BASE_DIR}/config.json.`,
    );
    if (options.manual) {
      consoleLogger.info(
        "Run `llm-proxy login` again; the authorize URL should include code=true and the platform callback redirect.",
      );
    } else {
      consoleLogger.info(
        "Run `llm-proxy login` again; the authorize URL should use a localhost callback and no code=true parameter.",
      );
    }
  });

program
  .command("import-claude-code")
  .description("Import the signed-in Claude Code OAuth session from macOS Keychain.")
  .option(
    "--service <name>",
    "Keychain service name",
    "Claude Code-credentials",
  )
  .action(async (options: { service: string }) => {
    const credentials = await loadClaudeCodeCredentialsFromKeychain(
      options.service,
    );
    const config = await configStore.load();
    await configStore.save(applyClaudeCodePreset(config));
    await credentialStore.save(credentials);
    consoleLogger.info(
      `Imported Claude Code OAuth credentials into ${BASE_DIR}/credentials.json.`,
    );
    consoleLogger.info(
      `Session expires ${new Date(credentials.expiresAt).toLocaleString()}.`,
    );
  });

const openai = program.command("openai").description("ChatGPT plan: the session behind gpt-* models.");

openai
  .command("login")
  .description("Sign in with ChatGPT in a browser and allow this proxy to use your plan.")
  .option("--port <number>", "fixed callback port, for example behind an SSH tunnel", toPort)
  .option("--timeout <seconds>", "how long to wait for the browser", toPositive)
  .action(async (options: { port?: number; timeout?: number }) => {
    await loginToOpenAi(
      {
        http: fetchHttpClient,
        clock: systemClock,
        browser: systemBrowser,
        logger: consoleLogger,
        sessions: openAiSessions,
      },
      {
        ...(options.port !== undefined ? { port: options.port } : {}),
        ...(options.timeout !== undefined ? { timeoutMs: options.timeout * 1000 } : {}),
      },
    );
    consoleLogger.info("You're using your ChatGPT plan: requests to gpt-* models now count against it.");
    consoleLogger.info(`Manage usage: ${CHATGPT_USAGE_URL}`);
  });

openai
  .command("logout")
  .description("Revoke the ChatGPT session and delete its tokens from this machine.")
  .action(async () => {
    const { revoked } = await logoutFromOpenAi({ http: fetchHttpClient, sessions: openAiSessions });
    consoleLogger.info("ChatGPT tokens deleted from this machine.");
    if (!revoked) {
      consoleLogger.warn(
        `OpenAI did not confirm the revocation. Disconnect the app in ChatGPT settings: ${CHATGPT_USAGE_URL}`,
      );
    }
  });

program
  .command("key")
  .description("Mint a new proxy key. Printed once; only its hash is stored.")
  .action(async () => {
    const config = await configStore.load();
    const key = generateProxyKey();
    await configStore.save({ ...config, proxyKeyHash: hashProxyKey(key) });

    if (config.proxyKeyHash) {
      consoleLogger.warn("Previous proxy key revoked.");
    }
    consoleLogger.info("Give this to your client as its API key (shown once):");
    process.stdout.write(`${key}\n`);
  });

program
  .command("start")
  .description("Run the proxy.")
  .option("--port <number>", "port to listen on", toPort)
  .option(
    "--host <address>",
    "bind address; anything but 127.0.0.1 exposes your session",
  )
  .action(async (options: { port?: number; host?: string }) => {
    const config = await configStore.load();
    await runProxy(config, options);
  });

program
  .command("install-service")
  .description("Run the proxy as a macOS launch agent: starts at login, restarts if it dies.")
  .action(async () => {
    const log = join(BASE_DIR, "logs", "proxy.log");
    await service.install({
      node: process.execPath,
      cli: join(INSTALL_DIR, "dist", "cli.js"),
      log,
    });
    consoleLogger.info(`Installed ${service.LABEL}. Log: ${log}`);
  });

program
  .command("uninstall-service")
  .description("Stop the launch agent and remove it.")
  .action(async () => {
    await service.uninstall();
    consoleLogger.info(`Removed ${service.LABEL}.`);
  });

program
  .command("update")
  .description("Pull the latest main, rebuild, and restart the launch agent if installed.")
  .action(async () => {
    const before = VERSION;
    await updateCheckout(INSTALL_DIR, (line) => consoleLogger.info(line));
    const version = (
      JSON.parse(readFileSync(join(INSTALL_DIR, "package.json"), "utf8")) as { version: string }
    ).version;
    if (process.platform === "darwin" && (await service.isInstalled())) {
      await service.restart();
      consoleLogger.info("Launch agent restarted.");
    } else {
      consoleLogger.info("Restart the proxy to load the new build.");
    }
    consoleLogger.info(`llm-proxy ${before} -> ${version}`);
  });

program
  .command("report")
  .description(
    "Usage report from Langfuse per project and model, with a short LLM analysis. " +
      "Settings: LANGFUSE_HOST, LANGFUSE_PUBLIC_KEY, LANGFUSE_SECRET_KEY, CPX_API_KEY " +
      "(env or <config dir>/report.env).",
  )
  .option("--days <number>", "period length; compared with the period before", "7")
  .option("--model <name>", "model for the analysis", "cpxsonnet")
  .option("--proxy <url>", "proxy for the analysis", "http://127.0.0.1:8787")
  .option("--no-llm", "numbers only, no model call")
  .option("--out <file>", "write markdown here instead of stdout")
  .action(
    async (options: { days: string; model: string; proxy: string; llm: boolean; out?: string }) => {
      const envFile = join(BASE_DIR, "report.env");
      if (existsSync(envFile)) process.loadEnvFile(envFile);
      const need = (name: string): string => {
        const value = process.env[name];
        if (!value) throw new Error(`${name} is not set (env or ${envFile})`);
        return value;
      };
      const days = Number(options.days);
      if (!(days > 0)) throw new Error("--days must be a positive number");
      const markdown = await buildReport({
        source: {
          host: process.env.LANGFUSE_HOST ?? process.env.LANGFUSE_BASE_URL ?? "https://cloud.langfuse.com",
          publicKey: need("LANGFUSE_PUBLIC_KEY"),
          secretKey: need("LANGFUSE_SECRET_KEY"),
        },
        days,
        ...(options.llm
          ? { llm: { url: options.proxy, key: need("CPX_API_KEY"), model: options.model } }
          : {}),
      });
      if (options.out) {
        mkdirSync(dirname(options.out), { recursive: true });
        writeFileSync(options.out, markdown);
        consoleLogger.info(`Report written to ${options.out}`);
      } else {
        process.stdout.write(markdown);
      }
    },
  );

program
  .command("status")
  .description("Report what is configured and whether a session is stored.")
  .option("--json", "machine-readable output on stdout")
  .action(async (options: { json?: boolean }) => {
    const config = await configStore.load();
    const report = statusReport({
      configDir: BASE_DIR,
      config,
      claude: await credentialStore.load(),
      openai: await readOpenAiSession(openAiSessions),
    });

    if (options.json) {
      process.stdout.write(JSON.stringify(report, null, 2) + "\n");
      return;
    }

    for (const [key, value] of Object.entries(report)) {
      consoleLogger.info(`${key.padEnd(26)} ${String(value)}`);
    }
  });

async function runProxy(
  config: Config,
  options: { port?: number; host?: string },
): Promise<void> {
  if (!config.proxyKeyHash) {
    throw new ConfigError(
      "No proxy key configured. Run `llm-proxy key` first.",
      "proxyKeyHash",
      "—",
    );
  }

  const tokens = new ClaudeSession(configStore, claudeTokenProvider);
  await tokens.connect();
  const openAiTokens = new OpenAiTokenProvider({
    sessions: openAiSessions,
    http: fetchHttpClient,
    clock: systemClock,
  });

  // Fail at startup rather than on the first request: a proxy that accepts a
  // connection and only then reports "not signed in" is much harder to debug.
  const subscriptions = await requireSession({ claude: tokens, openai: openAiTokens });

  const host = options.host ?? "127.0.0.1";
  if (host !== "127.0.0.1" && host !== "localhost") {
    consoleLogger.warn(
      `Binding ${host}: anyone who can reach this port and holds the proxy key can use your Claude and ChatGPT subscriptions.`,
    );
  }

  const stopTelemetry = startTelemetry(join(BASE_DIR, "otel.env"), consoleLogger);

  const running = await startProxyServer(
    {
      tokens,
      openAiTokens,
      proxyKeyHash: config.proxyKeyHash,
      upstream: config.upstream,
      logger: consoleLogger,
      usage: new FileUsageStore(join(BASE_DIR, "usage.jsonl")),
      router: { config: await loadRouterConfig(join(BASE_DIR, "router.json"), consoleLogger) },
    },
    options.port ?? config.port,
    host,
  );

  consoleLogger.info(`llm-proxy ${VERSION} listening on http://${host}:${running.port}`);
  consoleLogger.info(`Forwarding to ${config.upstream}`);
  consoleLogger.info(
    `Subscriptions: Claude ${subscriptions.claude ? "ready" : "not signed in"}, ChatGPT ${subscriptions.openai ? "ready" : "not signed in"}`,
  );
  consoleLogger.info(`Dashboard: http://${host}:${running.port}/dashboard`);

  for (const signal of ["SIGINT", "SIGTERM"] as const) {
    process.once(signal, () => {
      void running
        .close()
        .then(() => stopTelemetry?.())
        .then(() => process.exit(0));
    });
  }
}

async function claudeTokenProvider(oauth: Config["oauth"], clientId: string): Promise<TokenProvider> {
  const endpoints = await resolveEndpoints(oauth, fetchHttpClient);
  return new RefreshingTokenProvider({
    store: credentialStore,
    http: fetchHttpClient,
    clock: systemClock,
    clientId,
    clientSecret: oauth.clientSecret,
    tokenEndpoint: endpoints.tokenEndpoint,
    tokenRequestFormat: oauth.tokenRequestFormat,
    ...(process.platform === "darwin" ? { external: readClaudeCodeSession } : {}),
  });
}

/** Claude Code's current session; null when Keychain has none. */
async function readClaudeCodeSession(): Promise<Credentials | null> {
  try {
    return await loadClaudeCodeCredentialsFromKeychain();
  } catch {
    return null;
  }
}

function toPort(raw: string): number {
  const value = Number(raw);
  if (!Number.isInteger(value) || value < 1 || value > 65535) {
    throw new Error(`Invalid port "${raw}".`);
  }
  return value;
}

function toPositive(raw: string): number {
  const value = Number(raw);
  if (!Number.isFinite(value) || value <= 0) {
    throw new Error(`Expected a positive number, got "${raw}".`);
  }
  return value;
}

/** One place that turns our typed errors into guidance instead of a stack trace. */
export function reportFatal(error: unknown): number {
  if (error instanceof ConfigError) {
    consoleLogger.error(error.toGuidance());
    return 78; // EX_CONFIG
  }
  if (error instanceof OAuthError) {
    consoleLogger.error(error.message);
    return 77; // EX_NOPERM
  }
  consoleLogger.error(error instanceof Error ? error.message : String(error));
  return 1;
}

program.parseAsync(process.argv).catch((error: unknown) => {
  process.exitCode = reportFatal(error);
});
