export const OPENAI_MODEL_ALIASES: Readonly<Record<string, string>> = {
  cpxastra: "gpt-6.3-astra",
  cpxsol: "gpt-6.2-sol",
  cpxluna: "gpt-6-luna",
};

export interface ModelEntry {
  id: string;
  object: "model";
  owned_by: "openai";
  display_name: string;
}

export function isOpenAiModel(model: unknown): model is string {
  return typeof model === "string" && (model.startsWith("gpt-") || Object.hasOwn(OPENAI_MODEL_ALIASES, model));
}

export function resolveOpenAiModel(model: string): string {
  return OPENAI_MODEL_ALIASES[model] ?? model;
}

export interface ModelCatalog {
  models?: { slug?: string; display_name?: string; visibility?: string; multi_agent_version?: string | null }[];
}

const REFUSED_SUBAGENTS = new Set(["v2", "v3"]);

export function toCodexCatalog(catalog: ModelCatalog): ModelCatalog {
  return {
    ...catalog,
    // WORKAROUND: v2 and v3 subagents of Codex talk in agent_message items, which a ChatGPT plan refuses with subscription_sharing_unsupported_capability; v1 uses function calls. Remove when OpenAI accepts agent_message.
    models: (catalog.models ?? []).map((model) => (REFUSED_SUBAGENTS.has(model.multi_agent_version ?? "") ? { ...model, multi_agent_version: "v1" } : model)),
  };
}

export function toModelEntries(catalog: ModelCatalog): ModelEntry[] {
  const listed = (catalog.models ?? []).flatMap((model) =>
    model.slug && model.visibility === "list" ? [entry(model.slug, model.display_name ?? model.slug)] : [],
  );
  const available = new Set(listed.map((model) => model.id));
  const aliases = Object.entries(OPENAI_MODEL_ALIASES)
    .filter(([, target]) => available.has(target))
    .map(([alias, target]) => entry(alias, target));
  return [...listed, ...aliases];
}

function entry(id: string, displayName: string): ModelEntry {
  return { id, object: "model", owned_by: "openai", display_name: displayName };
}
