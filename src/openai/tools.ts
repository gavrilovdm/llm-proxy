import { invalidRequest } from "./failure.js";
import type { OutputItem } from "./events.js";

const CLIENT_NAMESPACE = "client_tools";

export interface Tool {
  type: string;
  name?: string;
  [field: string]: unknown;
}

export type ToolChoice =
  | string
  | { type: string; name?: string; mode?: string; tools?: { type: string; name?: string }[] };

export function toolFields(
  tools: Tool[],
  choice: ToolChoice | undefined,
): { tools?: Tool[]; tool_choice?: ToolChoice } {
  if (!tools.length) return {};
  const selection = narrow(tools, choice);
  return {
    tools: groupClientTools(selection.tools),
    ...(selection.choice !== undefined ? { tool_choice: selection.choice } : {}),
  };
}

export function withoutClientNamespace<T extends OutputItem>(item: T): T {
  if (item.namespace !== CLIENT_NAMESPACE) return item;
  const { namespace: _namespace, ...rest } = item;
  return rest as T;
}

export function ungroupClientTools(tools: Tool[]): Tool[] {
  return tools.flatMap((tool) =>
    tool.type === "namespace" && tool.name === CLIENT_NAMESPACE ? (tool.tools as Tool[]) : [tool],
  );
}

function narrow(tools: Tool[], choice: ToolChoice | undefined): { tools: Tool[]; choice: ToolChoice | undefined } {
  if (typeof choice === "object" && isClientTool(choice)) {
    return { tools: select(tools, [choice]), choice: "required" };
  }
  if (typeof choice === "object" && choice.type === "allowed_tools") {
    return { tools: select(tools, choice.tools ?? []), choice: choice.mode ?? "auto" };
  }
  return { tools, choice };
}

function select(tools: Tool[], wanted: { type: string; name?: string }[]): Tool[] {
  return wanted.map(({ type, name }) => {
    const tool = tools.find((candidate) => candidate.type === type && candidate.name === name);
    if (!tool) throw invalidRequest(`tool_choice names a tool that is not in tools: ${name ?? type}.`, "tool_choice");
    return tool;
  });
}

function groupClientTools(tools: Tool[]): Tool[] {
  const own = tools.filter(isClientTool);
  const hosted = tools.filter((tool) => !isClientTool(tool));
  if (!own.length) return hosted;
  return [
    { type: "namespace", name: CLIENT_NAMESPACE, description: "Tools provided by the client.", tools: own },
    ...hosted,
  ];
}

function isClientTool(tool: { type: string }): boolean {
  return tool.type === "function" || tool.type === "custom";
}
