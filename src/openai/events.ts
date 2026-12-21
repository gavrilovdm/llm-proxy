import type { TokenUsage } from "../proxy/openai-adapter.js";
import { failureFromEvent, OpenAiFailure, type OpenAiErrorBody } from "./failure.js";

export interface UrlCitation {
  type: "url_citation";
  start_index: number;
  end_index: number;
  title?: string;
  url: string;
}

export interface OutputItem {
  type: string;
  id?: string;
  phase?: string;
  call_id?: string;
  name?: string;
  namespace?: string;
  arguments?: string;
  [field: string]: unknown;
}

export interface OpenAiUsage {
  input_tokens?: number;
  output_tokens?: number;
  input_tokens_details?: { cached_tokens?: number; cache_write_tokens?: number };
  output_tokens_details?: { reasoning_tokens?: number };
}

export interface ResponseObject {
  id?: string;
  output?: OutputItem[];
  usage?: OpenAiUsage;
  error?: Partial<OpenAiErrorBody> | null;
  incomplete_details?: { reason?: string } | null;
  [field: string]: unknown;
}

export interface ResponseEvent {
  type: string;
  output_index?: number;
  content_index?: number;
  item_id?: string;
  item?: OutputItem;
  delta?: string;
  annotation?: UrlCitation;
  response?: ResponseObject;
  error?: Partial<OpenAiErrorBody>;
  [field: string]: unknown;
}

const PREAMBLE = new Set(["response.created", "response.in_progress", "response.queued", "response.metadata"]);

export function isPreamble(event: ResponseEvent): boolean {
  return PREAMBLE.has(event.type);
}

export function isFinal(event: ResponseEvent): boolean {
  return event.type === "response.completed" || event.type === "response.incomplete";
}

export function failureOf(event: ResponseEvent): OpenAiFailure | null {
  if (event.type === "response.failed") return failureFromEvent(event.response?.error);
  if (event.type === "error") return failureFromEvent(event.error ?? (event as Partial<OpenAiErrorBody>));
  return null;
}

export function endedEarly(): OpenAiFailure {
  return new OpenAiFailure(502, { message: "OpenAI's stream ended before the response was complete." });
}

export async function* readEvents(body: ReadableStream<Uint8Array>): AsyncGenerator<ResponseEvent> {
  const decoder = new TextDecoder();
  let buffer = "";
  for await (const chunk of body as unknown as AsyncIterable<Uint8Array>) {
    buffer += decoder.decode(chunk, { stream: true });
    const blocks = buffer.split(/\r?\n\r?\n/);
    buffer = blocks.pop() ?? "";
    for (const block of blocks) {
      const event = parseBlock(block);
      if (event) yield event;
    }
  }
  const last = parseBlock(buffer);
  if (last) yield last;
}

function parseBlock(block: string): ResponseEvent | null {
  const data = block
    .split(/\r?\n/)
    .filter((line) => line.startsWith("data:"))
    .map((line) => line.slice("data:".length).trim())
    .join("\n");
  if (!data || data === "[DONE]") return null;
  try {
    return JSON.parse(data) as ResponseEvent;
  } catch {
    throw new OpenAiFailure(502, { message: "OpenAI sent an event that cannot be read." });
  }
}

export function toTokenUsage(usage: OpenAiUsage | undefined): TokenUsage {
  const cacheRead = usage?.input_tokens_details?.cached_tokens ?? 0;
  const cacheWrite = usage?.input_tokens_details?.cache_write_tokens ?? 0;
  return {
    input: Math.max(0, (usage?.input_tokens ?? 0) - cacheRead - cacheWrite),
    output: usage?.output_tokens ?? 0,
    cacheRead,
    cacheWrite,
  };
}
