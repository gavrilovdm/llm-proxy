import { randomUUID } from "node:crypto";
import type { ServerResponse } from "node:http";
import type { Ask } from "./classifier.js";
import type { Provider } from "./cooldowns.js";
import type { Router, Runtime } from "./router.js";
import { isProjectName } from "../proxy/headers.js";

const RUNTIMES: readonly Runtime[] = ["claude", "codex"];
const PROVIDERS: readonly Provider[] = ["anthropic", "openai"];
const OUTCOMES = ["usage-limit", "signed-out"] as const;
const ISO_TIME = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})$/;

export function isRoutePath(path: string): boolean {
  return path === "/v1/route" || path === "/route";
}

export function isRouteReportPath(path: string): boolean {
  return path === "/v1/route/report" || path === "/route/report";
}

export async function handleRoute(
  body: unknown,
  response: ServerResponse,
  router: Router,
  ask: Ask,
  headerProject: string,
): Promise<void> {
  if (!isObject(body) || typeof body.profile !== "string") {
    refuse(response, "The body must be a JSON object with a profile.");
    return;
  }
  const runtimes = listOf(body.runtimes, RUNTIMES);
  const avoid = listOf(body.avoid_providers, PROVIDERS);
  if (
    runtimes === null ||
    avoid === null ||
    (body.text !== undefined && typeof body.text !== "string") ||
    (body.project !== undefined && (typeof body.project !== "string" || !isProjectName(body.project)))
  ) {
    refuse(response, "runtimes, avoid_providers, text or project has a wrong value.");
    return;
  }
  if (router.config.invalid) {
    write(response, 503, { error: { message: "~/.llm-proxy/router.json is not valid; fix it and restart the proxy.", type: "api_error", code: null } });
    return;
  }
  const profile = router.profile(body.profile);
  if (!profile) {
    refuse(response, `No profile named ${body.profile}.`);
    return;
  }

  const project = typeof body.project === "string" ? body.project : headerProject;
  if (!router.reachable(project, profile)) {
    write(response, 503, { error: { message: `No candidate of ${body.profile} is allowed for project ${project}.`, type: "api_error", code: null } });
    return;
  }
  const tier = await router.tier(body.profile, profile, typeof body.text === "string" ? body.text : null, ask, project);
  const skipped: string[] = [];
  const cooling: number[] = [];
  for (const candidate of router.list(profile, tier)) {
    const choice = router.choose(candidate);
    if ((runtimes.length && !runtimes.includes(choice.runtime)) || avoid.includes(choice.provider)) continue;
    if (!router.allows(project, choice.provider)) continue;
    if (router.cooldowns.cooling(choice.provider, candidate.model)) {
      skipped.push(candidate.model);
      cooling.push(router.cooldowns.remainingMs(choice.provider, candidate.model));
      continue;
    }
    router.logRoute(body.profile, tier, candidate.model, skipped);
    write(response, 200, {
      provider: choice.provider,
      model: candidate.model,
      effort: candidate.effort ?? null,
      runtime: choice.runtime,
      tier,
      decision_id: randomUUID(),
    });
    return;
  }

  router.logRoute(body.profile, tier, null, skipped);
  const message = `No candidate of ${body.profile} can start now.`;
  if (!cooling.length) {
    write(response, 503, { error: { message, type: "api_error", code: null } });
    return;
  }
  const seconds = Math.max(1, Math.ceil(Math.min(...cooling) / 1000));
  write(response, 503, { error: { message, type: "api_error", code: null }, retry_after: seconds }, { "retry-after": String(seconds) });
}

export function handleRouteReport(body: unknown, response: ServerResponse, router: Router): void {
  if (
    !isObject(body) ||
    !PROVIDERS.includes(body.provider as Provider) ||
    !OUTCOMES.includes(body.outcome as (typeof OUTCOMES)[number])
  ) {
    refuse(response, "The body needs a provider (anthropic, openai) and an outcome (usage-limit, signed-out).");
    return;
  }
  const provider = body.provider as Provider;
  const resetAt = parseReset(body.reset_at);
  if (resetAt === undefined || (body.model !== undefined && (typeof body.model !== "string" || !body.model))) {
    refuse(response, "reset_at must be an ISO time or epoch seconds, and model a model name.");
    return;
  }
  const model = typeof body.model === "string" ? body.model : undefined;
  if (body.outcome === "signed-out") router.cooldowns.observe(provider, { status: 401 });
  else if (resetAt !== null) router.cooldowns.holdUntil(provider, resetAt, model);
  else router.cooldowns.observe(provider, { status: 429, usageLimit: true, model });
  response.writeHead(204);
  response.end();
}


function parseReset(value: unknown): number | null | undefined {
  if (value === undefined || value === null) return null;
  if (typeof value === "number" && Number.isFinite(value)) return value * 1000;
  if (typeof value === "string") {
    if (!ISO_TIME.test(value)) return undefined;
    const at = Date.parse(value);
    return Number.isNaN(at) ? undefined : at;
  }
  return undefined;
}

function listOf<T extends string>(value: unknown, allowed: readonly T[]): T[] | null {
  if (value === undefined) return [];
  if (!Array.isArray(value) || !value.every((entry) => allowed.includes(entry as T))) return null;
  return value as T[];
}

function refuse(response: ServerResponse, message: string): void {
  write(response, 400, { error: { message, type: "invalid_request_error", code: null } });
}

function write(response: ServerResponse, status: number, payload: unknown, extra: Record<string, string> = {}): void {
  const body = JSON.stringify(payload);
  response.writeHead(status, { "content-type": "application/json", "content-length": Buffer.byteLength(body), ...extra });
  response.end(body);
}

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}
