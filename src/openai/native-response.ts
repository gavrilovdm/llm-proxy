import type { TokenUsage } from "../proxy/openai-adapter.js";
import { isFinal, toTokenUsage, type OutputItem, type ResponseEvent, type ResponseObject } from "./events.js";
import { ungroupClientTools, withoutClientNamespace, type Tool } from "./tools.js";

export class NativeResponse {
  text = "";
  usage: TokenUsage = toTokenUsage(undefined);
  final: ResponseObject | null = null;

  private readonly items: OutputItem[] = [];

  accept(event: ResponseEvent): ResponseEvent {
    const item = event.item && withoutClientNamespace(event.item);
    if (event.type === "response.output_item.done" && item) this.items.push(item);
    if (event.type === "response.output_text.delta") this.text += event.delta ?? "";
    const response = event.response && this.restore(event.response, isFinal(event));
    if (response && isFinal(event)) {
      this.final = response;
      this.usage = toTokenUsage(response.usage);
    }
    return { ...event, ...(item ? { item } : {}), ...(response ? { response } : {}) };
  }

  private restore(response: ResponseObject, final: boolean): ResponseObject {
    const output = final && !response.output?.length ? this.items : response.output?.map(withoutClientNamespace);
    return {
      ...response,
      ...(output ? { output } : {}),
      ...(Array.isArray(response.tools) ? { tools: ungroupClientTools(response.tools as Tool[]) } : {}),
    };
  }
}
