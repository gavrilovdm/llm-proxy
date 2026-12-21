import type { OpenAiChatCompletionRequest } from "../proxy/openai-adapter.js";
import { invalidRequest } from "./failure.js";
import { resolveOpenAiModel } from "./models.js";
import { normalizeInput, type PreparedRequest } from "./responses-request.js";
import { toolFields, type Tool, type ToolChoice } from "./tools.js";

export interface ChatRequest extends Omit<OpenAiChatCompletionRequest, "tools" | "tool_choice"> {
  tools?: ChatTool[] | null;
  tool_choice?: ChatToolChoice | null;
  web_search_options?: { search_context_size?: string; user_location?: ChatLocation | null } | null;
  reasoning_effort?: string | null;
  reasoning?: unknown;
  verbosity?: string | null;
  prompt_cache_key?: string | null;
  stream_options?: { include_usage?: boolean } | null;
}

interface ChatLocation {
  type: "approximate";
  approximate?: Record<string, unknown>;
}

interface ChatFunction {
  name: string;
  description?: string;
  parameters?: unknown;
  strict?: boolean | null;
}

type ChatTool = { type: string; function?: ChatFunction } & Partial<ChatFunction>;

type ToolReference = { type: string; name?: string; function?: { name: string } };

type ChatToolChoice =
  | string
  | (ToolReference & {
      mode?: string;
      tools?: ToolReference[];
      allowed_tools?: { mode?: string; tools?: ToolReference[] };
    });

interface ChatMessage {
  role: string;
  content?: unknown;
  tool_call_id?: string;
  tool_calls?: { id: string; function?: { name?: string; arguments?: string } }[];
}

interface ContentPart {
  type?: string;
  text?: string;
  refusal?: string;
  image_url?: string | { url?: string; detail?: string };
  file?: Record<string, unknown>;
}

const TRANSLATED = new Set([
  "model",
  "messages",
  "input",
  "instructions",
  "tools",
  "tool_choice",
  "parallel_tool_calls",
  "response_format",
  "web_search_options",
  "reasoning_effort",
  "reasoning",
  "verbosity",
  "prompt_cache_key",
  "stream",
  "stream_options",
  "store",
]);

export function wantsJson(request: ChatRequest): boolean {
  return request.response_format?.type === "json_schema" || request.response_format?.type === "json_object";
}

export function prepareChatRequest(request: ChatRequest): PreparedRequest {
  const source = request as unknown as Record<string, unknown>;
  const { instructions, input } = conversation(request);
  if (request.response_format?.type === "json_object") {
    input.push({ role: "developer", content: "Respond with a JSON object." });
  }
  const tools = (request.tools ?? []).map(toTool);
  if (request.web_search_options) tools.push(toWebSearch(request.web_search_options));
  const text = {
    ...(wantsJson(request) ? { format: toFormat(request) } : {}),
    ...(request.verbosity ? { verbosity: request.verbosity } : {}),
  };
  const fields = toolFields(tools, toToolChoice(request.tool_choice));

  return {
    body: {
      model: resolveOpenAiModel(request.model),
      ...(instructions ? { instructions } : {}),
      input,
      ...fields,
      ...(fields.tools && typeof request.parallel_tool_calls === "boolean"
        ? { parallel_tool_calls: request.parallel_tool_calls }
        : {}),
      ...(Object.keys(text).length ? { text } : {}),
      ...(request.reasoning_effort
        ? { reasoning: { effort: request.reasoning_effort } }
        : request.reasoning
          ? { reasoning: request.reasoning }
          : {}),
      ...(request.prompt_cache_key ? { prompt_cache_key: request.prompt_cache_key } : {}),
      store: false,
      stream: true,
    },
    dropped: Object.keys(source).filter(
      (name) => !TRANSLATED.has(name) && source[name] !== undefined && source[name] !== null,
    ),
  };
}

function conversation(request: ChatRequest): { instructions: string; input: unknown[] } {
  const given = (request as { instructions?: unknown }).instructions;
  const instructions = typeof given === "string" && given ? [given] : [];
  if (!Array.isArray(request.messages)) {
    return { instructions: instructions.join("\n\n"), input: normalizeInput(request.input) };
  }

  const input: unknown[] = [];
  for (const message of request.messages as ChatMessage[]) {
    if (message.role === "system" || message.role === "developer") {
      const text = plainText(message.content);
      if (text) instructions.push(text);
    } else {
      input.push(...toInputItems(message));
    }
  }
  if (input.length) return { instructions: instructions.join("\n\n"), input };
  return { instructions: "", input: [{ role: "developer", content: instructions.join("\n\n") }] };
}

function toInputItems(message: ChatMessage): unknown[] {
  if (message.role === "tool") {
    return [{ type: "function_call_output", call_id: message.tool_call_id, output: plainText(message.content) }];
  }
  if (message.role === "assistant") {
    const text = plainText(message.content);
    return [
      ...(text ? [{ role: "assistant", content: text }] : []),
      ...(message.tool_calls ?? []).map((call) => ({
        type: "function_call",
        call_id: call.id,
        name: call.function?.name,
        arguments: call.function?.arguments || "{}",
      })),
    ];
  }
  const content = typeof message.content === "string" ? message.content : contentParts(message.content).map(toInputPart);
  return content.length ? [{ role: "user", content }] : [];
}

function contentParts(content: unknown): ContentPart[] {
  if (content === undefined || content === null) return [];
  if (typeof content === "string") return [{ type: "text", text: content }];
  if (!Array.isArray(content)) throw invalidRequest("Message content must be text or a list of parts.", "messages");
  return content.map((part: unknown) => (typeof part === "string" ? { type: "text", text: part } : (part as ContentPart)));
}

function plainText(content: unknown): string {
  return contentParts(content)
    .map((part) => {
      const text = part.text ?? part.refusal;
      if (typeof text !== "string") throw unsupportedPart(part);
      return text;
    })
    .join("\n");
}

function toInputPart(part: ContentPart): unknown {
  if (typeof part.text === "string") return { type: "input_text", text: part.text };
  if (part.type === "image_url") {
    const image = typeof part.image_url === "string" ? { url: part.image_url } : part.image_url;
    return {
      type: "input_image",
      image_url: image?.url,
      ...(image && "detail" in image && image.detail ? { detail: image.detail } : {}),
    };
  }
  if (part.type === "file") return { type: "input_file", ...part.file };
  if (part.type === "input_image" || part.type === "input_file") return part;
  throw unsupportedPart(part);
}

function unsupportedPart(part: ContentPart): Error {
  return invalidRequest(`Message content of type ${part.type ?? "unknown"} is not supported for gpt-* models.`, "messages");
}

function toTool(tool: ChatTool): Tool {
  const definition = tool.function ?? tool;
  if (tool.type !== "function" || !definition.name) {
    throw invalidRequest(`Tools of type ${tool.type} are not supported in chat completions.`, "tools");
  }
  return {
    type: "function",
    name: definition.name,
    ...(definition.description ? { description: definition.description } : {}),
    parameters: definition.parameters ?? { type: "object", properties: {} },
    strict: definition.strict ?? false,
  };
}

function toWebSearch(options: NonNullable<ChatRequest["web_search_options"]>): Tool {
  return {
    type: "web_search",
    ...(options.search_context_size ? { search_context_size: options.search_context_size } : {}),
    ...(options.user_location
      ? { user_location: { type: "approximate", ...options.user_location.approximate } }
      : {}),
  };
}

function toToolChoice(choice: ChatToolChoice | null | undefined): ToolChoice | undefined {
  if (choice === null || choice === undefined) return undefined;
  if (typeof choice === "string") return choice;
  if (choice.type === "allowed_tools") {
    const allowed = choice.allowed_tools ?? choice;
    return {
      type: "allowed_tools",
      ...(allowed.mode ? { mode: allowed.mode } : {}),
      tools: (allowed.tools ?? []).map(toReference),
    };
  }
  return toReference(choice);
}

function toReference(reference: ToolReference): { type: string; name?: string } {
  const name = reference.function?.name ?? reference.name;
  return { type: reference.type, ...(name ? { name } : {}) };
}

function toFormat(request: ChatRequest): unknown {
  const format = request.response_format;
  if (format?.type !== "json_schema") return { type: "json_object" };
  const definition = format.json_schema as
    | { name?: string; description?: string; schema?: unknown; strict?: boolean | null }
    | undefined;
  return {
    type: "json_schema",
    name: definition?.name ?? "response",
    ...(definition?.description ? { description: definition.description } : {}),
    schema: definition?.schema ?? { type: "object" },
    strict: definition?.strict ?? false,
  };
}
