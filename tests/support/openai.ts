import { generateKeyPairSync, sign } from "node:crypto";
import type { OpenAiSession, OpenAiSessionStore } from "../../src/openai/session-file.js";
import { jsonResponse } from "./stubs.js";

const signingKeys = generateKeyPairSync("rsa", { modulusLength: 2048 });
const strangerKeys = generateKeyPairSync("rsa", { modulusLength: 2048 });

export const PLAN_SCOPES = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct";

export function jwksResponse(): Response {
  return jsonResponse({ keys: [{ ...signingKeys.publicKey.export({ format: "jwk" }), kid: "k1", alg: "RS256" }] });
}

export function idToken(claims: Record<string, unknown>, options: { forged?: boolean; alg?: string } = {}): string {
  const encode = (value: unknown) => Buffer.from(JSON.stringify(value)).toString("base64url");
  const body = `${encode({ alg: options.alg ?? "RS256", kid: "k1" })}.${encode(claims)}`;
  const key = options.forged ? strangerKeys.privateKey : signingKeys.privateKey;
  return `${body}.${sign("RSA-SHA256", Buffer.from(body), key).toString("base64url")}`;
}

export function memorySessions(
  initial: OpenAiSession | null = null,
): OpenAiSessionStore & { current: OpenAiSession | null } {
  return {
    current: initial,
    async load() {
      return this.current ? structuredClone(this.current) : null;
    },
    async save(session) {
      this.current = structuredClone(session);
    },
  };
}

export function signedInSession(expiresAt: number, overrides: Partial<OpenAiSession> = {}): OpenAiSession {
  return {
    hostId: "urn:uuid:host-1",
    clientId: "oaiapp_1",
    account: { subject: "user-1", email: "owner@example.com" },
    tokens: {
      accessToken: "openai-access-1",
      refreshToken: "openai-refresh-1",
      scopes: PLAN_SCOPES.split(" "),
      expiresAt,
    },
    ...overrides,
  };
}

export type StubEvent = { type: string; [field: string]: unknown };

export function sse(events: StubEvent[]): Response {
  const body = events.map((event) => `event: ${event.type}\ndata: ${JSON.stringify(event)}\n\n`).join("");
  return new Response(body, { status: 200, headers: { "content-type": "text/event-stream" } });
}

export const created: StubEvent = { type: "response.created", response: { id: "resp_1", status: "in_progress", output: [] } };

export function completed(response: Record<string, unknown> = {}): StubEvent {
  return {
    type: "response.completed",
    response: {
      id: "resp_1",
      object: "response",
      status: "completed",
      output: [],
      usage: {
        input_tokens: 100,
        input_tokens_details: { cached_tokens: 60, cache_write_tokens: 10 },
        output_tokens: 7,
        output_tokens_details: { reasoning_tokens: 2 },
      },
      ...response,
    },
  };
}

export function textEvents(parts: string[], outputIndex = 0, phase = "final_answer"): StubEvent[] {
  const item = { type: "message", id: `msg_${outputIndex}`, role: "assistant", phase };
  return [
    { type: "response.output_item.added", output_index: outputIndex, item: { ...item, content: [] } },
    ...parts.map((delta) => ({ type: "response.output_text.delta", output_index: outputIndex, delta })),
    {
      type: "response.output_item.done",
      output_index: outputIndex,
      item: { ...item, content: [{ type: "output_text", text: parts.join(""), annotations: [] }] },
    },
  ];
}

export function functionCallEvents(name: string, parts: string[], outputIndex = 0): StubEvent[] {
  const item = {
    type: "function_call",
    id: `fc_${outputIndex}`,
    call_id: `call_${outputIndex}`,
    namespace: "client_tools",
    name,
  };
  return [
    { type: "response.output_item.added", output_index: outputIndex, item: { ...item, arguments: "" } },
    ...parts.map((delta) => ({ type: "response.function_call_arguments.delta", output_index: outputIndex, delta })),
    { type: "response.output_item.done", output_index: outputIndex, item: { ...item, arguments: parts.join("") } },
  ];
}
