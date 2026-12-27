import type { IncomingMessage, ServerResponse } from "node:http";
import type { Logger, UsageStore } from "../ports.js";
import { startCallRecord } from "../proxy/call-record.js";
import type { Failure } from "../router/cooldowns.js";
import type { Fallback } from "../router/router.js";
import type { TokenUsage } from "../proxy/openai-adapter.js";
import { prepareChatRequest, wantsJson, type ChatRequest } from "./chat-request.js";
import { ChatTranslator } from "./chat-response.js";
import { OPENAI_API_URL } from "./endpoints.js";
import type { ResponseEvent } from "./events.js";
import { failureFromResponse, invalidRequest, OpenAiFailure } from "./failure.js";
import { isOpenAiModel, resolveOpenAiModel, toCodexCatalog, toModelEntries, type ModelCatalog, type ModelEntry } from "./models.js";
import { NativeResponse } from "./native-response.js";
import { prepareResponsesRequest, type PreparedRequest } from "./responses-request.js";
import { prepareSearchRequest, searchOutput } from "./search-request.js";
import { openAiAccessToken, openResponseStream, sessionHeaders, type OpenAiUpstream } from "./stream.js";

const MODEL_LIST_TIMEOUT_MS = 5_000;

export interface ForwardContext extends OpenAiUpstream {
  logger: Logger;
  usage?: UsageStore | undefined;
  observe?: ((failure: Failure) => void) | undefined;
  fallback?: Fallback | undefined;
  profile?: string | undefined;
}

interface Reply {
  readonly text: string;
  readonly usage: TokenUsage;
  frames(event: ResponseEvent): string[];
  closing: string;
  body(): unknown;
  errorFrame(failure: OpenAiFailure): string;
}

interface Call {
  model: string;
  stream: boolean;
  messages: unknown;
  session?: Record<string, string>;
  prepare(): PreparedRequest;
  reply(): Reply;
}

export async function forwardChat(
  chat: ChatRequest,
  request: IncomingMessage,
  response: ServerResponse,
  context: ForwardContext,
): Promise<void> {
  await forwardCall(
    {
      model: chat.model,
      stream: chat.stream === true,
      messages: chat.messages ?? chat.input,
      prepare: () => prepareChatRequest(chat),
      reply: () => chatReply(chat),
    },
    request,
    response,
    context,
  );
}

export async function forwardResponses(
  native: Record<string, unknown>,
  request: IncomingMessage,
  response: ServerResponse,
  context: ForwardContext,
): Promise<void> {
  await forwardCall(
    {
      model: typeof native.model === "string" ? native.model : "unknown",
      stream: native.stream === true,
      messages: native.input,
      session: sessionHeaders(request.headers),
      prepare: () => prepareResponsesRequest(native),
      reply: nativeReply,
    },
    request,
    response,
    context,
  );
}

export async function forwardSearch(
  search: Record<string, unknown>,
  request: IncomingMessage,
  response: ServerResponse,
  context: ForwardContext,
): Promise<void> {
  await forwardCall(
    {
      model: typeof search.model === "string" ? search.model : "unknown",
      stream: false,
      messages: search.commands,
      prepare: () => prepareSearchRequest(search),
      reply: () => nativeReply((native) => searchOutput(native.text, native.final)),
    },
    request,
    response,
    context,
  );
}

export async function listOpenAiModels(upstream: OpenAiUpstream): Promise<ModelEntry[]> {
  return toModelEntries(await fetchCatalog(upstream));
}

export async function codexCatalog(upstream: OpenAiUpstream): Promise<ModelCatalog> {
  const catalog = await fetchCatalog(upstream);
  if (!Array.isArray(catalog.models) || !catalog.models.some((model) => isOpenAiModel(model?.slug))) throw new Error("OpenAI answered without a list of models.");
  return toCodexCatalog(catalog);
}

async function fetchCatalog(upstream: OpenAiUpstream): Promise<ModelCatalog> {
  const deadline = AbortSignal.timeout(MODEL_LIST_TIMEOUT_MS);
  const expired = new Promise<never>((_resolve, reject) => {
    deadline.addEventListener("abort", () => reject(deadline.reason));
  });
  return Promise.race([fetchModels(upstream, deadline), expired]);
}

async function fetchModels(upstream: OpenAiUpstream, signal: AbortSignal): Promise<ModelCatalog> {
  const accessToken = await openAiAccessToken(upstream.tokens);
  const response = await upstream.http.send(
    new Request(`${OPENAI_API_URL}/models`, {
      headers: { authorization: `Bearer ${accessToken}` },
      signal,
    }),
  );
  if (!response.ok) throw await failureFromResponse(response);
  return (await response.json()) as ModelCatalog;
}

async function forwardCall(
  call: Call,
  request: IncomingMessage,
  response: ServerResponse,
  context: ForwardContext,
): Promise<void> {
  const controller = new AbortController();
  response.on("close", () => {
    if (!response.writableFinished) controller.abort();
  });
  const record = startCallRecord(
    request.headers,
    {
      provider: "openai",
      model: call.model,
      upstreamModel: resolveOpenAiModel(call.model),
      stream: call.stream,
      messages: call.messages,
      ...(context.profile ? { profile: context.profile } : {}),
    },
    context,
  );
  const reply = call.reply();
  let answerHeaders: Record<string, string> = {};

  try {
    const { body, dropped } = prepare(call);
    if (dropped.length) context.logger.info(`dropped model=${call.model} parameters=${dropped.join(",")}`);
    const upstream = await openResponseStream(body, context, controller.signal, call.session);
    answerHeaders = upstream.sessionHeaders;
    for await (const event of upstream.events) {
      const frames = reply.frames(event);
      if (call.stream) writeFrames(response, frames, answerHeaders);
    }
  } catch (error) {
    const failure = error instanceof OpenAiFailure ? error : null;
    record.fail(failure ? withoutUpstreamText(failure) : error, failure?.status);
    if (controller.signal.aborted) return;
    const seen: Failure = {
      status: failure?.status ?? null,
      retryAfter: failure?.retryAfter ?? null,
      usageLimit: isUsageLimit(failure),
      model: resolveOpenAiModel(call.model),
    };
    context.observe?.(seen);
    if (!failure) context.logger.error(error instanceof Error ? error.message : String(error));
    const written = failure ?? new OpenAiFailure(502, { message: "The request to OpenAI failed." });
    if (!response.headersSent && context.fallback?.takeOver(seen, async () => writeFailure(response, written, reply))) return;
    writeFailure(response, written, reply);
    return;
  }

  if (call.stream) response.end(reply.closing);
  else writeJson(response, 200, reply.body(), answerHeaders);
  record.succeed(reply.usage, reply.text);
}

export function isUsageLimit(failure: OpenAiFailure | null): boolean {
  const { code, type } = failure?.body ?? {};
  return /usage_limit/.test(`${code ?? ""} ${type ?? ""}`);
}

function withoutUpstreamText(failure: OpenAiFailure): Error {
  const { code } = failure.body;
  return new Error(`OpenAI call failed: ${failure.status}${code ? ` ${code}` : ""}`);
}

function prepare(call: Call): PreparedRequest {
  try {
    return call.prepare();
  } catch (error) {
    if (error instanceof TypeError) throw invalidRequest("The request body has a field of the wrong type.", "body");
    throw error;
  }
}

function chatReply(chat: ChatRequest): Reply {
  const translator = new ChatTranslator(chat.model, {
    json: wantsJson(chat),
    includeUsage: chat.stream_options?.include_usage === true,
  });
  return {
    get text() {
      return translator.text;
    },
    get usage() {
      return translator.usage;
    },
    frames: (event) => translator.accept(event).map((chunk) => `data: ${JSON.stringify(chunk)}\n\n`),
    closing: "data: [DONE]\n\n",
    body: () => translator.completion(),
    errorFrame: (failure) => `data: ${JSON.stringify({ error: failure.body })}\n\n`,
  };
}

function nativeReply(toBody: (native: NativeResponse) => unknown = (native) => native.final): Reply {
  const native = new NativeResponse();
  return {
    get text() {
      return native.text;
    },
    get usage() {
      return native.usage;
    },
    frames: (event) => [`event: ${event.type}\ndata: ${JSON.stringify(native.accept(event))}\n\n`],
    closing: "",
    body: () => toBody(native),
    errorFrame: (failure) =>
      `event: error\ndata: ${JSON.stringify({ param: null, ...failure.body, type: "error", error: failure.body })}\n\n`,
  };
}

function writeFrames(response: ServerResponse, frames: string[], headers: Record<string, string>): void {
  if (!frames.length) return;
  if (!response.headersSent) {
    response.writeHead(200, {
      ...headers,
      "content-type": "text/event-stream",
      "cache-control": "no-cache",
      connection: "keep-alive",
    });
  }
  response.write(frames.join(""));
}

function writeFailure(response: ServerResponse, failure: OpenAiFailure, reply: Reply): void {
  if (response.headersSent) {
    response.end(reply.errorFrame(failure));
    return;
  }
  writeJson(response, failure.status, { error: failure.body }, failure.retryAfter ? { "retry-after": failure.retryAfter } : {});
}

function writeJson(response: ServerResponse, status: number, payload: unknown, headers: Record<string, string>): void {
  const body = JSON.stringify(payload);
  response.writeHead(status, {
    ...headers,
    "content-type": "application/json",
    "content-length": Buffer.byteLength(body),
  });
  response.end(body);
}
