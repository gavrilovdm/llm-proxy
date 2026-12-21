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

export function toModelEntries(catalog: {
  models?: { slug?: string; display_name?: string; visibility?: string }[];
}): ModelEntry[] {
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
