import { completed, created, sse, textEvents } from "./openai.js";
import { jsonResponse } from "./stubs.js";

export const ANTHROPIC_MESSAGES = "https://api.anthropic.com/v1/messages";

export function claudeMessage(text = "hello", model = "claude-opus-5-6"): Response {
  return jsonResponse({
    id: "msg_1",
    type: "message",
    role: "assistant",
    model,
    content: [{ type: "text", text }],
    stop_reason: "end_turn",
    usage: { input_tokens: 3, output_tokens: 2 },
  });
}

export function claudeRating(rating: Record<string, unknown>): Response {
  return jsonResponse({
    id: "msg_2",
    type: "message",
    role: "assistant",
    model: "claude-haiku-5-5",
    content: [{ type: "tool_use", id: "tu_1", name: "structured_output", input: rating }],
    stop_reason: "tool_use",
    usage: { input_tokens: 5, output_tokens: 5 },
  });
}

export function openAiText(text = "pong"): Response {
  return sse([created, ...textEvents([text]), completed()]);
}

export async function sentBody(request: Request): Promise<Record<string, any>> {
  return JSON.parse(await request.clone().text());
}

export function isClassifierCall(body: Record<string, any>): boolean {
  return JSON.stringify(body).includes("You rate a request");
}

export function claudeStream(events: Record<string, unknown>[]): Response {
  const body = events.map((event) => `event: ${String(event.type)}\ndata: ${JSON.stringify(event)}\n\n`).join("");
  return new Response(body, { status: 200, headers: { "content-type": "text/event-stream" } });
}

export const claudeStart = { type: "message_start", message: { usage: { input_tokens: 3 } } };

export function claudeTextEvents(text: string): Record<string, unknown>[] {
  return [
    { type: "content_block_start", index: 0, content_block: { type: "text", text: "" } },
    { type: "content_block_delta", index: 0, delta: { type: "text_delta", text } },
    { type: "content_block_stop", index: 0 },
    { type: "message_delta", delta: { stop_reason: "end_turn" }, usage: { output_tokens: 2 } },
    { type: "message_stop" },
  ];
}

export function claudeStreamError(type: string, message = "upstream trouble"): Record<string, unknown> {
  return { type: "error", error: { type, message } };
}
