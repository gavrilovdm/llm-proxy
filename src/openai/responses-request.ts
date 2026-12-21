import { invalidRequest } from "./failure.js";
import { isOpenAiModel, resolveOpenAiModel } from "./models.js";
import { toolFields, type Tool, type ToolChoice } from "./tools.js";

export interface PreparedRequest {
  body: Record<string, unknown>;
  dropped: string[];
}

const UNSUPPORTED = [
  "max_output_tokens",
  "max_tool_calls",
  "metadata",
  "moderation",
  "multi_agent",
  "prompt",
  "prompt_cache_retention",
  "safety_identifier",
  "service_tier",
  "stream_options",
  "temperature",
  "top_logprobs",
  "top_p",
  "truncation",
  "user",
];

export function prepareResponsesRequest(request: Record<string, unknown>): PreparedRequest {
  if (!isOpenAiModel(request.model)) {
    throw invalidRequest("/v1/responses serves gpt-* models only. Use /v1/chat/completions for Claude.", "model");
  }
  for (const field of ["previous_response_id", "conversation", "background"]) {
    if (request[field]) {
      throw invalidRequest(
        `${field} is not available with a ChatGPT plan: nothing is stored. Send the whole conversation in input.`,
        field,
      );
    }
  }

  if (request.tools && !Array.isArray(request.tools)) throw invalidRequest("tools must be a list.", "tools");

  const { model, input, tools, tool_choice: toolChoice, ...rest } = request;
  for (const field of ["previous_response_id", "conversation", "background", "store", "stream"]) delete rest[field];
  const dropped = UNSUPPORTED.filter((field) => rest[field] !== undefined && rest[field] !== null);
  for (const field of UNSUPPORTED) delete rest[field];

  return {
    body: {
      ...rest,
      model: resolveOpenAiModel(model as string),
      input: normalizeInput(input),
      ...toolFields((tools as Tool[] | null | undefined) ?? [], (toolChoice as ToolChoice | null) ?? undefined),
      store: false,
      stream: true,
    },
    dropped,
  };
}

export function normalizeInput(input: unknown): unknown[] {
  if (typeof input === "string") return [{ role: "user", content: input }];
  if (input === undefined || input === null) return [];
  if (!Array.isArray(input)) throw invalidRequest("input must be text or a list.", "input");
  return input.map((item: unknown) => {
    if (typeof item === "string") return { role: "user", content: item };
    const message = item as { role?: string } | null;
    return message?.role === "system" ? { ...message, role: "developer" } : item;
  });
}
