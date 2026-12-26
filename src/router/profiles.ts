import { readFile } from "node:fs/promises";
import type { Logger } from "../ports.js";
import { isProjectName } from "../proxy/headers.js";
import type { Provider } from "./cooldowns.js";

export type ClassifierMode = "off" | "shadow" | "on";

export interface Candidate {
  model: string;
  effort?: string;
}

export interface Profile {
  candidates: Candidate[];
  high?: Candidate[];
}

export interface RouterConfig {
  classifier: ClassifierMode;
  profiles: Readonly<Record<string, Profile>>;
  projects?: Readonly<Record<string, { providers: Provider[] }>>;
  invalid?: boolean;
}

const opus = (effort: string): Candidate => ({ model: "claude-opus-5-6", effort });
const astra = (effort: string): Candidate => ({ model: "gpt-6.3-astra", effort });
const sol = (effort: string): Candidate => ({ model: "gpt-6.2-sol", effort });
const sonnet = (effort: string): Candidate => ({ model: "claude-sonnet-5-6", effort });
const haiku: Candidate = { model: "claude-haiku-5-5" };
const luna: Candidate = { model: "gpt-6-luna" };

export const CLASSIFY_PROFILE = "classify";

export const SHIPPED_PROFILES: Readonly<Record<string, Profile>> = {
  planning: { candidates: [opus("medium"), astra("medium")], high: [opus("high"), astra("high")] },
  review: { candidates: [opus("medium"), astra("medium")], high: [opus("high"), astra("high")] },
  coding: { candidates: [sol("high"), opus("low")], high: [sol("high"), opus("medium")] },
  research: { candidates: [sol("medium"), sonnet("medium")], high: [sol("high"), opus("medium")] },
  verification: { candidates: [sol("medium"), sonnet("medium")], high: [sol("high"), opus("medium")] },
  analysis: { candidates: [sol("medium"), sonnet("medium")] },
  simple: { candidates: [haiku, luna], high: [sonnet("medium"), sol("medium")] },
  [CLASSIFY_PROFILE]: { candidates: [haiku, luna] },
};

export const DEFAULT_ROUTER_CONFIG: RouterConfig = { classifier: "shadow", profiles: SHIPPED_PROFILES };

export const INVALID_ROUTER_CONFIG: RouterConfig = { ...DEFAULT_ROUTER_CONFIG, invalid: true };

const MODES: readonly ClassifierMode[] = ["off", "shadow", "on"];
const PROVIDERS: readonly Provider[] = ["anthropic", "openai"];
const KEYS: readonly string[] = ["classifier", "profiles", "projects"];

export async function loadRouterConfig(path: string, logger: Logger): Promise<RouterConfig> {
  let text: string;
  try {
    text = await readFile(path, "utf8");
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === "ENOENT") return DEFAULT_ROUTER_CONFIG;
    logger.warn(`router: ${path} could not be read, auto requests and routes are refused until it is fixed`);
    return INVALID_ROUTER_CONFIG;
  }
  try {
    return parseRouterConfig(JSON.parse(text));
  } catch (error) {
    const reason = error instanceof SyntaxError ? "not valid JSON" : error instanceof Error ? error.message : String(error);
    logger.warn(`router: ${path} is not valid (${reason}), auto requests and routes are refused until it is fixed`);
    return INVALID_ROUTER_CONFIG;
  }
}

export function parseRouterConfig(value: unknown): RouterConfig {
  if (!isObject(value)) throw new Error("the file must hold a JSON object");
  const unknown = Object.keys(value).find((key) => !KEYS.includes(key));
  if (unknown !== undefined) throw new Error(`unknown key ${unknown}`);
  const classifier = value.classifier ?? DEFAULT_ROUTER_CONFIG.classifier;
  if (!MODES.includes(classifier as ClassifierMode)) throw new Error("classifier must be off, shadow or on");
  const profiles: Record<string, Profile> = { ...SHIPPED_PROFILES };
  if (value.profiles !== undefined) {
    if (!isObject(value.profiles)) throw new Error("profiles must be an object");
    for (const [name, profile] of Object.entries(value.profiles)) profiles[name] = parseProfile(name, profile);
  }
  if (value.projects === undefined) return { classifier: classifier as ClassifierMode, profiles };
  if (!isObject(value.projects)) throw new Error("projects must be an object");
  const projects: Record<string, { providers: Provider[] }> = {};
  for (const [name, project] of Object.entries(value.projects)) {
    if (!isProjectName(name)) throw new Error(`project ${name} is not a name the x-cpx-project header can carry`);
    const providers = isObject(project) ? project.providers : undefined;
    if (!Array.isArray(providers) || !providers.every((entry) => PROVIDERS.includes(entry as Provider))) {
      throw new Error(`projects.${name}.providers must list anthropic or openai`);
    }
    projects[name] = { providers: providers as Provider[] };
  }
  return { classifier: classifier as ClassifierMode, profiles, projects };
}

function parseProfile(name: string, value: unknown): Profile {
  if (!isObject(value)) throw new Error(`profile ${name} must be an object`);
  const candidates = parseCandidates(`${name}.candidates`, value.candidates);
  if (!candidates.length) throw new Error(`profile ${name} needs at least one candidate`);
  return value.high === undefined ? { candidates } : { candidates, high: parseCandidates(`${name}.high`, value.high) };
}

function parseCandidates(where: string, value: unknown): Candidate[] {
  if (!Array.isArray(value)) throw new Error(`${where} must be a list`);
  return value.map((entry, index) => {
    if (!isObject(entry) || typeof entry.model !== "string" || !entry.model) {
      throw new Error(`${where}[${index}] needs a model`);
    }
    if (entry.effort !== undefined && typeof entry.effort !== "string") throw new Error(`${where}[${index}].effort must be text`);
    return entry.effort === undefined ? { model: entry.model } : { model: entry.model, effort: entry.effort };
  });
}

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}
