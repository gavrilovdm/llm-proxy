import type { TokenUsage } from "../proxy/openai-adapter.js";
import { isFinal, toTokenUsage, type OpenAiUsage, type ResponseEvent, type UrlCitation } from "./events.js";

interface ChatAnnotation {
  type: "url_citation";
  url_citation: Omit<UrlCitation, "type">;
}

interface ChatToolCall {
  index: number;
  id: string;
  type: "function";
  function: { name: string; arguments: string };
}

export class ChatTranslator {
  text = "";
  usage: TokenUsage = toTokenUsage(undefined);

  private readonly id = `chatcmpl-${Date.now().toString(36)}`;
  private readonly created = Math.floor(Date.now() / 1000);
  private readonly annotations: ChatAnnotation[] = [];
  private readonly toolCalls = new Map<number, ChatToolCall>();
  private readonly skippedItems = new Set<number>();
  private refusal = "";
  private currentMessage: number | null = null;
  private currentPart: number | null = null;
  private partStart = 0;
  private started = false;
  private finishReason = "stop";
  private rawUsage: OpenAiUsage | undefined;

  constructor(
    private readonly model: string,
    private readonly options: { json: boolean; includeUsage: boolean },
  ) {}

  accept(event: ResponseEvent): unknown[] {
    const deltas = this.toDeltas(event);
    const chunks = deltas.map((delta) => this.chunk(delta, null));
    if (!isFinal(event)) return chunks;

    this.rawUsage = event.response?.usage;
    this.usage = toTokenUsage(this.rawUsage);
    this.finishReason = this.toFinishReason(event);
    return [
      ...chunks,
      this.chunk(this.withRole({}), this.finishReason),
      ...(this.options.includeUsage ? [{ ...this.envelope("chat.completion.chunk"), choices: [], usage: this.chatUsage() }] : []),
    ];
  }

  completion(): unknown {
    const toolCalls = [...this.toolCalls.values()].map(({ index: _index, ...call }) => call);
    return {
      ...this.envelope("chat.completion"),
      choices: [
        {
          index: 0,
          message: {
            role: "assistant",
            content: this.text || (toolCalls.length || this.refusal ? null : ""),
            refusal: this.refusal || null,
            ...(toolCalls.length ? { tool_calls: toolCalls } : {}),
            ...(this.annotations.length ? { annotations: this.annotations } : {}),
          },
          finish_reason: this.finishReason,
        },
      ],
      usage: this.chatUsage(),
    };
  }

  private toDeltas(event: ResponseEvent): Record<string, unknown>[] {
    const index = event.output_index ?? 0;
    switch (event.type) {
      case "response.output_item.added":
        if (event.item?.type === "message" && event.item.phase === "commentary" && this.options.json) {
          this.skippedItems.add(index);
        }
        return event.item?.type === "function_call" ? [this.startToolCall(index, event)] : [];
      case "response.output_text.delta":
        return this.skippedItems.has(index) || !event.delta
          ? []
          : [this.appendText(index, event.content_index ?? 0, event.delta)];
      case "response.output_text.annotation.added":
        return this.skippedItems.has(index) || event.annotation?.type !== "url_citation"
          ? []
          : [this.appendCitation(event.annotation)];
      case "response.refusal.delta":
        this.refusal += event.delta ?? "";
        return [this.withRole({ refusal: event.delta ?? "" })];
      case "response.function_call_arguments.delta":
        return this.appendArguments(index, event.delta ?? "");
      case "response.output_item.done":
        return this.finishToolCall(index, event);
      default:
        return [];
    }
  }

  private appendText(index: number, part: number, delta: string): Record<string, unknown> {
    let content = delta;
    if (this.currentMessage !== index) {
      const separator = this.text ? "\n\n" : "";
      this.currentMessage = index;
      this.currentPart = null;
      content = separator + delta;
    }
    if (this.currentPart !== part) {
      this.currentPart = part;
      this.partStart = this.text.length + content.length - delta.length;
    }
    this.text += content;
    return this.withRole({ content });
  }

  private appendCitation(citation: UrlCitation): Record<string, unknown> {
    const { type, ...source } = citation;
    const annotation: ChatAnnotation = {
      type,
      url_citation: {
        ...source,
        start_index: source.start_index + this.partStart,
        end_index: source.end_index + this.partStart,
      },
    };
    this.annotations.push(annotation);
    return this.withRole({ annotations: [annotation] });
  }

  private startToolCall(index: number, event: ResponseEvent): Record<string, unknown> {
    const call: ChatToolCall = {
      index: this.toolCalls.size,
      id: event.item?.call_id ?? "",
      type: "function",
      function: { name: event.item?.name ?? "", arguments: "" },
    };
    this.toolCalls.set(index, call);
    return this.withRole({ tool_calls: [structuredClone(call)] });
  }

  private appendArguments(index: number, delta: string): Record<string, unknown>[] {
    const call = this.toolCalls.get(index);
    if (!call || !delta) return [];
    call.function.arguments += delta;
    return [{ tool_calls: [{ index: call.index, function: { arguments: delta } }] }];
  }

  private finishToolCall(index: number, event: ResponseEvent): Record<string, unknown>[] {
    if (event.item?.type !== "function_call") return [];
    const start = this.toolCalls.has(index) ? [] : [this.startToolCall(index, event)];
    const received = this.toolCalls.get(index)!.function.arguments;
    return [...start, ...(received ? [] : this.appendArguments(index, event.item.arguments ?? ""))];
  }

  private toFinishReason(event: ResponseEvent): string {
    if (event.type === "response.incomplete") {
      return event.response?.incomplete_details?.reason === "content_filter" ? "content_filter" : "length";
    }
    return this.toolCalls.size ? "tool_calls" : "stop";
  }

  private withRole(delta: Record<string, unknown>): Record<string, unknown> {
    if (this.started) return delta;
    this.started = true;
    return { role: "assistant", ...delta };
  }

  private chunk(delta: Record<string, unknown>, finishReason: string | null): unknown {
    return {
      ...this.envelope("chat.completion.chunk"),
      choices: [{ index: 0, delta, finish_reason: finishReason }],
    };
  }

  private envelope(object: string) {
    return { id: this.id, object, created: this.created, model: this.model };
  }

  private chatUsage(): unknown {
    const input = this.rawUsage?.input_tokens ?? 0;
    const output = this.rawUsage?.output_tokens ?? 0;
    return {
      prompt_tokens: input,
      completion_tokens: output,
      total_tokens: input + output,
      prompt_tokens_details: { cached_tokens: this.usage.cacheRead },
      completion_tokens_details: {
        reasoning_tokens: this.rawUsage?.output_tokens_details?.reasoning_tokens ?? 0,
      },
    };
  }
}
