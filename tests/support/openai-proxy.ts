import { generateProxyKey, hashProxyKey } from "../../src/keys.js";
import type { TokenProvider, UsageRecord } from "../../src/ports.js";
import { startProxyServer, type RunningProxy } from "../../src/proxy/server.js";
import type { RouterOptions } from "../../src/router/router.js";
import { completed, created, sse, textEvents } from "./openai.js";
import { stubHttp } from "./stubs.js";

export const PROXY_KEY = generateProxyKey();
export const OPENAI_TOKEN = "openai-access-token";
export const RESPONSES_URL = "https://api.openai.com/v1/responses";

const running: RunningProxy[] = [];

export async function closeProxies(): Promise<void> {
  await Promise.all(running.splice(0).map((proxy) => proxy.close()));
}

export async function startProxy(
  options: {
    handler?: (request: Request) => Response | Promise<Response>;
    claudeTokens?: TokenProvider;
    openAiTokens?: TokenProvider;
    router?: RouterOptions;
  } = {},
) {
  const http = stubHttp(options.handler ?? (() => sse([created, ...textEvents(["pong"]), completed()])));
  const lines: string[] = [];
  const records: UsageRecord[] = [];
  const log = (line: string) => void lines.push(line);
  const proxy = await startProxyServer(
    {
      tokens: options.claudeTokens ?? { getAccessToken: async () => "anthropic-oauth-token" },
      openAiTokens: options.openAiTokens ?? { getAccessToken: async () => OPENAI_TOKEN },
      proxyKeyHash: hashProxyKey(PROXY_KEY),
      upstream: "https://api.anthropic.com",
      logger: { info: log, warn: log, error: log },
      http,
      usage: { append: async (record) => void records.push(record), since: async () => records },
      ...(options.router ? { router: options.router } : {}),
    },
    0,
  );
  running.push(proxy);

  const send = (path: string, body?: unknown, init: RequestInit = {}) =>
    fetch(`http://127.0.0.1:${proxy.port}${path}`, {
      method: body === undefined ? "GET" : "POST",
      headers: { "x-api-key": PROXY_KEY, "content-type": "application/json", "x-cpx-project": "job-agent" },
      ...(body === undefined ? {} : { body: JSON.stringify(body) }),
      ...init,
    });
  return {
    http,
    lines,
    records,
    send,
    chat: (body: Record<string, unknown> = {}, init?: RequestInit) =>
      send("/v1/chat/completions", { model: "gpt-6-luna", messages: [{ role: "user", content: "ping" }], ...body }, init),
  };
}

export async function sseData(response: Response): Promise<any[]> {
  return (await response.text())
    .split("\n")
    .filter((line) => line.startsWith("data: ") && line !== "data: [DONE]")
    .map((line) => JSON.parse(line.slice("data: ".length)));
}
