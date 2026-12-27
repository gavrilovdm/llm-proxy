import { createServer, type IncomingMessage, type Server, type ServerResponse } from "node:http";
import { Readable } from "node:stream";
import { pipeline } from "node:stream/promises";
import type { AddressInfo } from "node:net";
import type { HttpClient, Logger, RouteNote, TokenProvider, UsageStore } from "../ports.js";
import {
  isDashboardApi,
  isDashboardPage,
  writeDashboardPage,
  writeUsageSummary,
} from "../dashboard/routes.js";
import { OAuthError } from "../errors.js";
import { verifyProxyKey } from "../keys.js";
import {
  buildDownstreamHeaders,
  buildUpstreamHeaders,
  extractProject,
  extractProxyKey,
} from "./headers.js";
import { fetchHttpClient } from "../adapters.js";
import { VERSION } from "../version.js";
import { startCallRecord, type CallRecord } from "./call-record.js";
import type { ChatRequest } from "../openai/chat-request.js";
import { OpenAiFailure } from "../openai/failure.js";
import { codexCatalog, forwardChat, forwardResponses, forwardSearch, isUsageLimit, listOpenAiModels, type ForwardContext } from "../openai/forward.js";
import { isOpenAiModel, resolveOpenAiModel, type ModelEntry } from "../openai/models.js";
import { lastUserText, parseRating, tierOf, type Ask } from "../router/classifier.js";
import type { Failure, Provider } from "../router/cooldowns.js";
import { autoProfile, fallsBack, Router, type Fallback, type RouterOptions } from "../router/router.js";
import type { Candidate } from "../router/profiles.js";
import { handleRoute, handleRouteReport, isRoutePath, isRouteReportPath } from "../router/routes.js";
import { ChatTranslator } from "../openai/chat-response.js";
import { prepareChatRequest } from "../openai/chat-request.js";
import { openResponseStream } from "../openai/stream.js";
import {
  MODEL_ALIASES,
  toAnthropicMessagesRequest,
  toOpenAiChatCompletion,
  toTokenUsage,
  writeOpenAiStream,
  type AnthropicMessageResponse,
  type StreamError,
  type OpenAiChatCompletionRequest,
  type TokenUsage,
} from "./openai-adapter.js";

/**
 * The localhost proxy.
 *
 * Accepts Anthropic-shaped requests authenticated with a locally-minted proxy
 * key, and replays them upstream with the account's Anthropic OAuth token. Bodies
 * are streamed in both directions and never buffered — a buffering proxy would
 * turn token-by-token SSE into one long pause followed by a wall of text.
 *
 * Two independent gates guard the forwarding path: the proxy key proves the
 * caller is the local client we minted it for, and the OAuth session supplies
 * the upstream Anthropic credential. The session is checked per request rather
 * than once at startup, so refresh and revocation behavior is visible on a
 * long-running proxy instead of at its next restart.
 */

export interface ProxyServerOptions {
  /** Supplies the Anthropic OAuth access token forwarded upstream. */
  tokens: TokenProvider;
  /** sha256 of the proxy key. Requests are refused outright when absent. */
  proxyKeyHash: string | null;
  upstream: string;
  logger: Logger;
  /** Injected so tests can point at a stub instead of the network. */
  http?: HttpClient;
  /** Chat calls for the dashboard; without it the dashboard shows nothing. */
  usage?: UsageStore;
  openAiTokens?: TokenProvider;
  router?: RouterOptions;
}

const OPENAI_NOT_CONNECTED: TokenProvider = {
  getAccessToken: async () => {
    throw new OAuthError("Not signed in to ChatGPT. Run `llm-proxy openai login`.", "login_required");
  },
};

/** Methods RFC 9110 defines as having no body worth forwarding. */
const BODYLESS = new Set(["GET", "HEAD", "DELETE", "OPTIONS"]);

export function createProxyServer(options: ProxyServerOptions): Server {
  const http = options.http ?? fetchHttpClient;
  const router = new Router(options.router ?? {}, options.logger);

  return createServer((request, response) => {
    logAccess(request, response, options.logger);
    handle(request, response, options, http, router).catch((error: unknown) => {
      options.logger.error(describe(error));
      writeError(response, 502, "api_error", "Upstream request failed.");
    });
  });
}

/**
 * One line per request.
 *
 * This is the only signal that distinguishes a client actually routed through
 * the proxy from one that silently kept talking to its own provider, so it logs
 * before authentication rather than only on the forwarding path.
 */
function logAccess(
  request: IncomingMessage,
  response: ServerResponse,
  logger: Logger,
): void {
  const startedAt = Date.now();
  const method = request.method ?? "GET";
  const path = (request.url ?? "/").split("?")[0];
  response.on("finish", () => {
    logger.info(
      `${method} ${path} -> ${response.statusCode} ${Date.now() - startedAt}ms`,
    );
  });
}

async function handle(
  request: IncomingMessage,
  response: ServerResponse,
  options: ProxyServerOptions,
  http: HttpClient,
  router: Router,
): Promise<void> {
  if (request.url === "/healthz") {
    writeJson(response, 200, { status: "ok", version: VERSION });
    return;
  }

  const path = (request.url ?? "/").split("?")[0] ?? "/";
  if (request.method === "GET" && isDashboardPage(path)) {
    writeDashboardPage(response);
    return;
  }

  if (!options.proxyKeyHash) {
    writeError(
      response,
      401,
      "authentication_error",
      "No proxy key configured. Run `llm-proxy key` to mint one.",
    );
    return;
  }

  if (!verifyProxyKey(extractProxyKey(request.headers), options.proxyKeyHash)) {
    // Same message for absent and wrong keys: distinguishing them tells a
    // prober which half of the problem to work on.
    writeError(response, 401, "authentication_error", "Invalid proxy key.");
    return;
  }

  if (request.method === "GET" && isDashboardApi(path)) {
    await writeUsageSummary(
      response,
      options.usage ?? { append: async () => {}, since: async () => [] },
      new URL(request.url ?? "/", "http://localhost"),
    );
    return;
  }

  if (request.method === "POST" && (isRoutePath(path) || isRouteReportPath(path))) {
    const body = await readJson(request).catch((error: unknown) => {
      if (error instanceof SyntaxError) return null;
      throw error;
    });
    if (isRoutePath(path)) {
      const ask = askFor(request, options, http, openAiContext(options, http, router), router);
      await handleRoute(body, response, router, ask, extractProject(request.headers));
    } else handleRouteReport(body, response, router);
    return;
  }

  await forward(request, response, options, http, router);
}

function openAiContext(options: ProxyServerOptions, http: HttpClient, router: Router): ForwardContext {
  return {
    tokens: options.openAiTokens ?? OPENAI_NOT_CONNECTED,
    http,
    logger: options.logger,
    usage: options.usage,
    observe: (failure) => router.cooldowns.observe("openai", failure),
  };
}

async function forward(
  request: IncomingMessage,
  response: ServerResponse,
  options: ProxyServerOptions,
  http: HttpClient,
  router: Router,
): Promise<void> {
  const url = new URL(request.url ?? "/", options.upstream);
  const method = request.method ?? "GET";
  const openAi = openAiContext(options, http, router);

  const forwardNative = method.toUpperCase() === "POST" ? nativeRoute(url.pathname) : undefined;
  if (forwardNative) {
    const native = await readJson(request).catch((error: unknown) => {
      if (error instanceof SyntaxError) return null;
      throw error;
    });
    if (typeof native !== "object" || native === null) {
      writeError(response, 400, "invalid_request_error", "The request body must be a JSON object.");
      return;
    }
    await forwardNative(native as Record<string, unknown>, request, response, openAi);
    return;
  }

  if (method.toUpperCase() === "POST" && isOpenAiChatCompletionsPath(url.pathname)) {
    const chat = (await readJson(request)) as OpenAiChatCompletionRequest;
    options.logger.info(`chat model=${chat.model} stream=${chat.stream === true}`);
    const profile = autoProfile(chat.model);
    if (profile !== null) {
      await forwardAuto(chat, profile, request, response, options, http, openAi, router);
      return;
    }
    if (isOpenAiModel(chat.model)) {
      await forwardChat(chat as unknown as ChatRequest, request, response, openAi);
      return;
    }
    const accessToken = await claudeAccessToken(options, response, router);
    if (accessToken) await forwardOpenAiChatCompletion(chat, request, response, options, http, accessToken, observeClaude(router));
    return;
  }

  if (method.toUpperCase() === "GET" && isOpenAiModelsPath(url.pathname)) {
    if (url.searchParams.has("client_version")) {
      await forwardCodexCatalog(response, openAi);
      return;
    }
    await forwardModelList(request, response, options, http, openAi, router);
    return;
  }

  const accessToken = await claudeAccessToken(options, response, router);
  if (!accessToken) return;

  // If the client hangs up mid-stream, stop paying for the upstream generation.
  const controller = new AbortController();
  response.on("close", () => {
    if (!response.writableEnded) controller.abort();
  });

  const hasBody = !BODYLESS.has(method.toUpperCase());
  const upstreamRequest = new Request(url, {
    method,
    headers: buildUpstreamHeaders(request.headers, accessToken),
    signal: controller.signal,
    ...(hasBody
      ? {
          body: Readable.toWeb(request) as ReadableStream<Uint8Array>,
          // Required by undici whenever the body is a stream: it declares that
          // we finish sending before we start reading.
          duplex: "half",
        }
      : {}),
  } as RequestInit);

  const upstreamResponse = await http.send(upstreamRequest);
  if (upstreamResponse.status === 429 || upstreamResponse.status === 401) {
    router.cooldowns.observe("anthropic", await claudeFailure(upstreamResponse));
  }

  response.writeHead(
    upstreamResponse.status,
    buildDownstreamHeaders(upstreamResponse.headers),
  );

  if (!upstreamResponse.body) {
    response.end();
    return;
  }

  // flushHeaders + pipeline keeps SSE chunks moving as they arrive rather than
  // collecting in Node's outgoing buffer.
  response.flushHeaders();
  try {
    await pipeline(
      Readable.fromWeb(upstreamResponse.body as import("node:stream/web").ReadableStream),
      response,
    );
  } catch (error) {
    // The client going away mid-stream is normal, not an incident.
    if (!controller.signal.aborted) throw error;
  }
}

function isOpenAiChatCompletionsPath(pathname: string): boolean {
  return pathname === "/v1/chat/completions" || pathname === "/chat/completions";
}

function nativeRoute(pathname: string): typeof forwardResponses | undefined {
  switch (pathname.replace(/^\/v1\//, "/")) {
    case "/responses":
      return forwardResponses;
    case "/alpha/search":
      return forwardSearch;
    default:
      return undefined;
  }
}

function isOpenAiModelsPath(pathname: string): boolean {
  return pathname === "/v1/models" || pathname === "/models";
}

async function claudeAccessToken(
  options: ProxyServerOptions,
  response: ServerResponse,
  router: Router,
): Promise<string | null> {
  try {
    return await options.tokens.getAccessToken();
  } catch (error) {
    if (!(error instanceof OAuthError) || error.code !== "login_required") throw error;
    router.cooldowns.observe("anthropic", { status: 401 });
    writeError(response, 401, "authentication_error", error.message);
    return null;
  }
}

interface ClaudeRouting {
  observe: (failure: Failure) => void;
  fallback?: Fallback;
  route?: RouteNote;
  effort?: string;
}

const USAGE_CREDITS = /usage credits/i;

const ROUTER_INVALID = "~/.llm-proxy/router.json is not valid; fix it and restart the proxy.";

const CLAUDE_EFFORTS = new Set(["low", "medium", "high", "xhigh", "max"]);

const STREAM_ERROR_STATUS: Readonly<Record<string, number>> = {
  invalid_request_error: 400,
  authentication_error: 401,
  billing_error: 402,
  permission_error: 403,
  not_found_error: 404,
  conflict_error: 409,
  request_too_large: 413,
  rate_limit_error: 429,
  api_error: 500,
  overloaded_error: 529,
};

function claudeEffort(requested: unknown, candidate: string | undefined): string | undefined {
  if (!candidate) return undefined;
  return typeof requested === "string" && CLAUDE_EFFORTS.has(requested) ? requested : candidate;
}

function withEffort(anthropicRequest: unknown, effort: string | undefined): unknown {
  if (!effort) return anthropicRequest;
  const body = anthropicRequest as Record<string, unknown>;
  return { ...body, output_config: { ...(body.output_config as object | undefined), effort } };
}

function streamFailure(error: StreamError): Failure & { status: number } {
  const status = STREAM_ERROR_STATUS[error.type] ?? 500;
  return {
    status,
    retryAfter: null,
    usageLimit: status === 429 && /usage[ _]limit/i.test(error.message),
    modelRefused: status === 429 && USAGE_CREDITS.test(error.message),
  };
}

function observeClaude(router: Router): ClaudeRouting {
  return { observe: (failure) => router.cooldowns.observe("anthropic", failure) };
}

async function claudeFailure(upstreamResponse: Response, model?: string): Promise<Failure> {
  const text = await upstreamResponse.clone().text().catch(() => "");
  const rejected = upstreamResponse.headers.get("anthropic-ratelimit-unified-status") === "rejected";
  return {
    status: upstreamResponse.status,
    retryAfter: upstreamResponse.headers.get("retry-after"),
    usageLimit: rejected || /usage[ _]limit/i.test(text),
    modelRefused: upstreamResponse.status === 429 && !rejected && USAGE_CREDITS.test(text),
    model,
    accountLimit: rejected,
  };
}

function startClaudeRecord(chat: OpenAiChatCompletionRequest, request: IncomingMessage, options: ProxyServerOptions, route?: RouteNote): CallRecord {
  return startCallRecord(
    request.headers,
    {
      model: chat.model,
      upstreamModel: MODEL_ALIASES[chat.model] ?? chat.model,
      stream: chat.stream === true,
      messages: chat.messages ?? chat.input,
      route,
    },
    options,
  );
}

async function forwardOpenAiChatCompletion(
  openAiRequest: OpenAiChatCompletionRequest,
  request: IncomingMessage,
  response: ServerResponse,
  options: ProxyServerOptions,
  http: HttpClient,
  accessToken: string,
  routing: ClaudeRouting,
): Promise<void> {
  const anthropicRequest = toAnthropicMessagesRequest(openAiRequest);
  const headers = buildUpstreamHeaders(request.headers, accessToken);
  headers.set("content-type", "application/json");
  const record = startClaudeRecord(openAiRequest, request, options, routing.route);

  let usage: TokenUsage;
  let answer = "";
  const send = (body: unknown) =>
    http.send(
      new Request(new URL("/v1/messages", options.upstream), {
        method: "POST",
        headers,
        body: JSON.stringify(body),
      }),
    );
  try {
    let upstreamResponse: Response;
    try {
      upstreamResponse = await send(withEffort(anthropicRequest, routing.effort));
      if (routing.effort && upstreamResponse.status === 400 && /effort|output_config/.test(await upstreamResponse.clone().text().catch(() => ""))) {
        options.logger.info(`route effort-dropped model=${openAiRequest.model}`);
        upstreamResponse = await send(anthropicRequest);
      }
    } catch (error) {
      if (routing.fallback?.takeOver({ status: null }, async () => writeError(response, 502, "api_error", "Upstream request failed."))) {
        record.fail(error);
        return;
      }
      throw error;
    }

    if (!upstreamResponse.ok || !upstreamResponse.body) {
      record.fail(new Error(`Upstream answered ${upstreamResponse.status}`), upstreamResponse.status);
      const failure = await claudeFailure(upstreamResponse, MODEL_ALIASES[openAiRequest.model] ?? openAiRequest.model);
      routing.observe(failure);
      if (routing.fallback?.takeOver(failure, () => pipeUpstream(response, upstreamResponse))) return;
      await pipeUpstream(response, upstreamResponse);
      return;
    }

    if (openAiRequest.stream) {
      const fallback = routing.fallback;
      let streamed: Awaited<ReturnType<typeof writeOpenAiStream>>;
      try {
        streamed = await writeOpenAiStream(response, upstreamResponse, openAiRequest.model, fallback !== undefined);
      } catch (error) {
        if (fallback && !response.headersSent && fallback.takeOver({ status: null }, async () => writeError(response, 502, "api_error", "Upstream request failed."))) {
          record.fail(error);
          return;
        }
        throw error;
      }
      const streamError = streamed.error;
      if (streamError) {
        const failure = { ...streamFailure(streamError), model: MODEL_ALIASES[openAiRequest.model] ?? openAiRequest.model };
        record.fail(new Error(`Upstream stream failed: ${streamError.type}`), failure.status);
        routing.observe(failure);
        const write = async () => writeError(response, failure.status, streamError.type, streamError.message);
        if (!fallback?.takeOver(failure, write)) await write();
        return;
      }
      ({ usage, text: answer } = streamed);
    } else {
      let anthropic: AnthropicMessageResponse;
      try {
        anthropic = (await upstreamResponse.json()) as AnthropicMessageResponse;
      } catch (error) {
        if (routing.fallback && !response.headersSent && routing.fallback.takeOver({ status: null }, async () => writeError(response, 502, "api_error", "Upstream request failed."))) {
          record.fail(error);
          return;
        }
        throw error;
      }
      const completion = toOpenAiChatCompletion(anthropic, openAiRequest.model);
      writeJson(response, 200, completion);
      usage = toTokenUsage(anthropic.usage);
      const choice = (completion as { choices?: { message?: { content?: unknown } }[] }).choices?.[0];
      answer = typeof choice?.message?.content === "string" ? choice.message.content : "";
    }
  } catch (error) {
    record.fail(error);
    throw error;
  }
  record.succeed(usage, answer);
}

async function forwardAuto(
  chat: OpenAiChatCompletionRequest,
  profileName: string,
  request: IncomingMessage,
  response: ServerResponse,
  options: ProxyServerOptions,
  http: HttpClient,
  openAi: ForwardContext,
  router: Router,
): Promise<void> {
  if (router.config.invalid) {
    writeOpenAiError(response, 503, "api_error", ROUTER_INVALID);
    return;
  }
  const profile = router.profile(profileName);
  if (!profile) {
    writeOpenAiError(response, 400, "invalid_request_error", `No profile named ${profileName}. GET /v1/models lists the auto/<profile> names.`);
    return;
  }
  const project = extractProject(request.headers);
  if (!router.reachable(project, profile)) {
    writeOpenAiError(response, 503, "api_error", `No candidate of ${profileName} is allowed for project ${project}.`);
    return;
  }
  const tier = await router.tier(profileName, profile, lastUserText(chat.messages ?? chat.input), askFor(request, options, http, openAi, router), project);
  const skipped: string[] = [];
  const cooling: number[] = [];
  const last: { write: (() => Promise<void>) | null } = { write: null };

  for (const candidate of router.list(profile, tier)) {
    const { provider } = router.choose(candidate);
    if (!router.allows(project, provider)) continue;
    if (router.cooldowns.cooling(provider, candidate.model)) {
      skipped.push(candidate.model);
      cooling.push(router.cooldowns.remainingMs(provider, candidate.model));
      continue;
    }
    let tookOver = false;
    const fallback: Fallback = {
      takeOver: (failure, writeLater) => {
        if (!fallsBack(failure.status)) return false;
        tookOver = true;
        last.write = writeLater;
        return true;
      },
    };
    const route: RouteNote = { profile: profileName, tier, ...(skipped.length ? { skipped: [...skipped] } : {}) };
    try {
      await sendCandidate(chat, candidate, provider, route, fallback, request, response, options, http, openAi, router);
    } finally {
      if (!tookOver) router.logRoute(profileName, tier, candidate.model, skipped);
    }
    if (!tookOver) return;
    skipped.push(candidate.model);
  }

  router.logRoute(profileName, tier, null, skipped);
  if (last.write) {
    await last.write();
    return;
  }
  if (!cooling.length) {
    writeOpenAiError(response, 503, "api_error", `No candidate of ${profileName} is allowed for project ${project}.`);
    return;
  }
  const seconds = Math.max(1, Math.ceil(Math.min(...cooling) / 1000));
  writeOpenAiError(response, 503, "api_error", `Every candidate of ${profileName} is in a cooldown.`, String(seconds));
}

async function sendCandidate(
  chat: OpenAiChatCompletionRequest,
  candidate: Candidate,
  provider: Provider,
  route: RouteNote,
  fallback: Fallback,
  request: IncomingMessage,
  response: ServerResponse,
  options: ProxyServerOptions,
  http: HttpClient,
  openAi: ForwardContext,
  router: Router,
): Promise<void> {
  if (provider === "openai") {
    const routed = chat as unknown as ChatRequest;
    const body: ChatRequest = {
      ...routed,
      model: candidate.model,
      ...(candidate.effort && !routed.reasoning_effort ? { reasoning_effort: candidate.effort } : {}),
    };
    await forwardChat(body, request, response, { ...openAi, fallback, route });
    return;
  }
  const effort = claudeEffort(chat.reasoning_effort, candidate.effort);
  const routing: ClaudeRouting = { ...observeClaude(router), fallback, route, ...(effort ? { effort } : {}) };
  const claudeChat = { ...chat, model: candidate.model };
  let accessToken: string;
  try {
    accessToken = await options.tokens.getAccessToken();
  } catch (error) {
    const signedOut = error instanceof OAuthError && error.code === "login_required";
    startClaudeRecord(claudeChat, request, options, route).fail(new Error("No Claude access token"), signedOut ? 401 : undefined);
    if (signedOut) {
      routing.observe({ status: 401 });
      const write = async () => writeError(response, 401, "authentication_error", error.message);
      if (!fallback.takeOver({ status: 401 }, write)) await write();
      return;
    }
    options.logger.error(describe(error));
    const write = async () => writeError(response, 502, "api_error", "Upstream request failed.");
    if (!fallback.takeOver({ status: null }, write)) await write();
    return;
  }
  await forwardOpenAiChatCompletion(claudeChat, request, response, options, http, accessToken, routing);
}

class ClassifierRefused extends Error {
  constructor(readonly status: number) {
    super(`classifier answered ${status}`);
  }
}

interface ClassifierAnswer {
  usage: TokenUsage;
  text: string;
}

function askFor(request: IncomingMessage, options: ProxyServerOptions, http: HttpClient, openAi: ForwardContext, router: Router): Ask {
  return async ({ model, chat, project, profile, mode }, signal) => {
    const viaOpenAi = isOpenAiModel(model);
    const record = startCallRecord(
      request.headers,
      {
        provider: viaOpenAi ? "openai" : "anthropic",
        project,
        model,
        upstreamModel: viaOpenAi ? resolveOpenAiModel(model) : (MODEL_ALIASES[model] ?? model),
        stream: false,
        messages: chat.messages,
        route: { profile, classifier: mode },
      },
      options,
    );
    try {
      const call = viaOpenAi
        ? askOpenAi(model, chat, signal, openAi)
        : askClaude(model, chat, signal, request, options, http, router);
      const answer = await Promise.race([call, rejectOnAbort(signal)]);
      const rating = parseRating(answer.text);
      record.succeed(answer.usage, answer.text, { tier: tierOf(rating), ...(rating ? { rating } : {}) });
      return rating;
    } catch (error) {
      const failure = new Error("The classifier call failed.");
      if (error instanceof Error) failure.name = error.name;
      record.fail(failure, error instanceof ClassifierRefused ? error.status : undefined);
      throw error;
    }
  };
}

function rejectOnAbort(signal: AbortSignal): Promise<never> {
  return new Promise((_resolve, reject) => {
    signal.addEventListener("abort", () => reject(signal.reason), { once: true });
  });
}

async function askOpenAi(model: string, chat: ChatRequest, signal: AbortSignal, openAi: ForwardContext): Promise<ClassifierAnswer> {
  const translator = new ChatTranslator(model, { json: true, includeUsage: false });
  try {
    const { events } = await openResponseStream(prepareChatRequest(chat).body, openAi, signal);
    for await (const event of events) translator.accept(event);
  } catch (error) {
    if (!(error instanceof OpenAiFailure)) throw error;
    openAi.observe?.({ status: error.status, retryAfter: error.retryAfter, usageLimit: isUsageLimit(error), model });
    throw new ClassifierRefused(error.status);
  }
  return { usage: translator.usage, text: completionText(translator.completion()) };
}

async function askClaude(
  model: string,
  chat: ChatRequest,
  signal: AbortSignal,
  request: IncomingMessage,
  options: ProxyServerOptions,
  http: HttpClient,
  router: Router,
): Promise<ClassifierAnswer> {
  let accessToken: string;
  try {
    accessToken = await options.tokens.getAccessToken();
  } catch (error) {
    if (error instanceof OAuthError && error.code === "login_required") router.cooldowns.observe("anthropic", { status: 401 });
    throw error;
  }
  const headers = buildUpstreamHeaders(request.headers, accessToken);
  headers.set("content-type", "application/json");
  const upstreamResponse = await http.send(
    new Request(new URL("/v1/messages", options.upstream), {
      method: "POST",
      headers,
      body: JSON.stringify(toAnthropicMessagesRequest(chat as unknown as OpenAiChatCompletionRequest)),
      signal,
    }),
  );
  if (!upstreamResponse.ok) {
    if (upstreamResponse.status === 429 || upstreamResponse.status === 401) router.cooldowns.observe("anthropic", await claudeFailure(upstreamResponse, model));
    options.logger.info(`route classifier model=${model} status=${upstreamResponse.status}`);
    throw new ClassifierRefused(upstreamResponse.status);
  }
  const message = (await upstreamResponse.json()) as AnthropicMessageResponse;
  return { usage: toTokenUsage(message.usage), text: completionText(toOpenAiChatCompletion(message, model)) };
}

function completionText(completion: unknown): string {
  const content = (completion as { choices?: { message?: { content?: unknown } }[] }).choices?.[0]?.message?.content;
  return typeof content === "string" ? content : "";
}

async function forwardCodexCatalog(response: ServerResponse, openAi: ForwardContext): Promise<void> {
  try {
    writeJson(response, 200, await codexCatalog(openAi));
  } catch (error) {
    openAi.logger.warn(`OpenAI models unavailable: ${describe(error)}`);
    const failure = error instanceof OpenAiFailure ? error : new OpenAiFailure(502, { message: "OpenAI's model list is unavailable." });
    writeJson(response, failure.status, { error: failure.body }, failure.retryAfter ? { "retry-after": failure.retryAfter } : {});
  }
}

/**
 * The upstream model list plus our aliases.
 *
 * Without the aliases here, a client that validates the requested model against
 * this list rejects them before sending a single request.
 */
async function forwardModelList(
  request: IncomingMessage,
  response: ServerResponse,
  options: ProxyServerOptions,
  http: HttpClient,
  openAi: ForwardContext,
  router: Router,
): Promise<void> {
  const profiles = router.profileNames().map((name) => ({ id: `auto/${name}`, object: "model", owned_by: "llm-proxy", display_name: `profile ${name}` }));
  const openAiModels = listOpenAiModels(openAi).catch((error: unknown): ModelEntry[] => {
    if (!(error instanceof OpenAiFailure && error.body.code === "login_required")) options.logger.warn(`OpenAI models unavailable: ${describe(error)}`);
    return [];
  });
  const claude = await fetchClaudeModels(request, options, http).catch((error: unknown) => ({ error }));
  const openAiEntries = await openAiModels;

  if ("models" in claude) {
    writeJson(response, 200, {
      ...claude.models,
      data: [...(claude.models.data ?? []), ...claudeAliases(), ...openAiEntries, ...profiles],
    });
  } else if (openAiEntries.length) {
    const reason = "refused" in claude ? `HTTP ${claude.refused.status}` : describe(claude.error);
    if (!isLoginRequired(claude)) options.logger.warn(`Claude models unavailable: ${reason}`);
    writeJson(response, 200, { object: "list", data: [...openAiEntries, ...profiles] });
  } else if ("refused" in claude) {
    await pipeUpstream(response, claude.refused);
  } else if (isLoginRequired(claude)) {
    writeError(response, 401, "authentication_error", describe(claude.error));
  } else {
    throw claude.error;
  }
}

function isLoginRequired(result: object): boolean {
  return "error" in result && result.error instanceof OAuthError && result.error.code === "login_required";
}

async function fetchClaudeModels(
  request: IncomingMessage,
  options: ProxyServerOptions,
  http: HttpClient,
): Promise<{ models: { data?: unknown[] } } | { refused: Response }> {
  const accessToken = await options.tokens.getAccessToken();
  const upstreamResponse = await http.send(
    new Request(new URL("/v1/models", options.upstream), {
      method: "GET",
      headers: buildUpstreamHeaders(request.headers, accessToken),
    }),
  );
  if (!upstreamResponse.ok) return { refused: upstreamResponse };
  return { models: (await upstreamResponse.json()) as { data?: unknown[] } };
}

function claudeAliases(): unknown[] {
  return Object.entries(MODEL_ALIASES).map(([alias, target]) => ({
    id: alias,
    object: "model",
    owned_by: "anthropic",
    display_name: target,
  }));
}

async function pipeUpstream(
  response: ServerResponse,
  upstreamResponse: Response,
): Promise<void> {
  response.writeHead(
    upstreamResponse.status,
    buildDownstreamHeaders(upstreamResponse.headers),
  );
  if (!upstreamResponse.body) {
    response.end();
    return;
  }
  await pipeline(
    Readable.fromWeb(
      upstreamResponse.body as import("node:stream/web").ReadableStream,
    ),
    response,
  );
}

async function readJson(request: IncomingMessage): Promise<unknown> {
  const chunks: Buffer[] = [];
  for await (const chunk of request) {
    chunks.push(Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk));
  }
  return JSON.parse(Buffer.concat(chunks).toString("utf8"));
}

export interface RunningProxy {
  port: number;
  close(): Promise<void>;
}

/**
 * Bind the proxy.
 *
 * Defaults to 127.0.0.1. Binding the wildcard would expose an endpoint that
 * spends the user's Anthropic session to everyone on their network, so the
 * caller has to ask for that explicitly.
 */
export async function startProxyServer(
  options: ProxyServerOptions,
  port: number,
  host = "127.0.0.1",
): Promise<RunningProxy> {
  const server = createProxyServer(options);

  await new Promise<void>((resolve, reject) => {
    server.once("error", reject);
    server.listen(port, host, resolve);
  });

  const address = server.address() as AddressInfo;
  return {
    port: address.port,
    close: () =>
      new Promise<void>((resolve) => {
        server.close(() => resolve());
        server.closeAllConnections();
      }),
  };
}

/** Anthropic's error envelope, so client SDKs parse our failures natively. */
export function writeError(
  response: ServerResponse,
  status: number,
  type: string,
  message: string,
): void {
  if (response.headersSent) {
    response.end();
    return;
  }
  writeJson(response, status, { type: "error", error: { type, message } });
}

function writeJson(
  response: ServerResponse,
  status: number,
  payload: unknown,
  extra: Record<string, string> = {},
): void {
  const body = JSON.stringify(payload);
  response.writeHead(status, {
    "content-type": "application/json",
    "content-length": Buffer.byteLength(body),
    ...extra,
  });
  response.end(body);
}

export function writeOpenAiError(response: ServerResponse, status: number, type: string, message: string, retryAfter?: string): void {
  writeJson(response, status, { error: { message, type, code: null } }, retryAfter ? { "retry-after": retryAfter } : {});
}

function describe(error: unknown): string {
  if (!(error instanceof Error)) return String(error);
  const cause =
    typeof error.cause === "object" &&
    error.cause !== null &&
    "message" in error.cause
      ? `: ${(error.cause as { message: string }).message}`
      : "";
  return `${error.message}${cause}`;
}
