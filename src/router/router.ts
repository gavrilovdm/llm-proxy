import { isOpenAiModel } from "../openai/models.js";
import type { Clock, Logger } from "../ports.js";
import { rate, tierOf, type Ask, type ClassifierCall, type Rating, type Tier } from "./classifier.js";
import { Cooldowns, type Failure, type Provider } from "./cooldowns.js";
import { CLASSIFY_PROFILE, DEFAULT_ROUTER_CONFIG, type Candidate, type Profile, type RouterConfig } from "./profiles.js";

export const AUTO_PREFIX = "auto/";
export const CLASSIFIER_TIMEOUT_MS = 5_000;

export type Runtime = "claude" | "codex";

export interface Fallback {
  takeOver(failure: Failure, writeLater: () => Promise<void>): boolean;
}

export interface Choice {
  candidate: Candidate;
  provider: Provider;
  runtime: Runtime;
}

export interface RouterOptions {
  config?: RouterConfig;
  clock?: Clock;
  wait?: (ms: number) => Promise<void>;
}

export function providerOf(model: string): Provider {
  return isOpenAiModel(model) ? "openai" : "anthropic";
}

export function runtimeOf(provider: Provider): Runtime {
  return provider === "anthropic" ? "claude" : "codex";
}

export function autoProfile(model: unknown): string | null {
  return typeof model === "string" && model.startsWith(AUTO_PREFIX) ? model.slice(AUTO_PREFIX.length) : null;
}

export function fallsBack(status: number | null): boolean {
  return status === null || status === 429 || status === 401 || status === 403 || status >= 500;
}

export class Router {
  readonly config: RouterConfig;
  readonly cooldowns: Cooldowns;
  private readonly wait: (ms: number) => Promise<void>;

  constructor(
    options: RouterOptions,
    private readonly logger: Logger,
  ) {
    this.config = options.config ?? DEFAULT_ROUTER_CONFIG;
    this.cooldowns = new Cooldowns(options.clock ?? { now: () => Date.now() });
    this.wait = options.wait ?? ((ms) => new Promise((resolve) => setTimeout(resolve, ms).unref()));
  }

  profile(name: string): Profile | undefined {
    return Object.hasOwn(this.config.profiles, name) ? this.config.profiles[name] : undefined;
  }

  allows(project: string, provider: Provider): boolean {
    const limited = this.config.projects && Object.hasOwn(this.config.projects, project) ? this.config.projects[project] : undefined;
    return !limited || limited.providers.includes(provider);
  }

  reachable(project: string, profile: Profile): boolean {
    return [...profile.candidates, ...(profile.high ?? [])].some((candidate) => this.allows(project, providerOf(candidate.model)));
  }

  profileNames(): string[] {
    return Object.keys(this.config.profiles);
  }

  list(profile: Profile, tier: Tier): Candidate[] {
    return tier === "high" && profile.high?.length ? profile.high : profile.candidates;
  }

  choose(candidate: Candidate): Choice {
    const provider = providerOf(candidate.model);
    return { candidate, provider, runtime: runtimeOf(provider) };
  }

  async tier(profileName: string, profile: Profile, text: string | null, ask: Ask, project: string): Promise<Tier> {
    const mode = this.config.classifier;
    if (mode === "off" || text === null || profileName === CLASSIFY_PROFILE || !profile.high?.length) return "standard";
    if (mode === "shadow") {
      void this.rating(text, ask, { project, profile: profileName, mode }).then((rating) =>
        this.logger.info(`route-shadow profile=${profileName} would=${tierOf(rating)}`),
      );
      return "standard";
    }
    return tierOf(await this.rating(text, ask, { project, profile: profileName, mode }));
  }

  logRoute(profile: string, tier: Tier, model: string | null, skipped: string[]): void {
    this.logger.info(`route profile=${profile} tier=${tier} model=${model ?? "none"} skipped=${skipped.join(",")}`);
  }

  private async rating(text: string, ask: Ask, call: Omit<ClassifierCall, "model" | "chat">): Promise<Rating | null> {
    const classify = this.profile(CLASSIFY_PROFILE);
    const candidate = classify?.candidates.find((entry) => {
      const provider = providerOf(entry.model);
      return this.allows(call.project, provider) && !this.cooldowns.cooling(provider, entry.model);
    });
    if (!candidate) return null;
    return rate(text, { ...call, model: candidate.model }, ask, () => this.wait(CLASSIFIER_TIMEOUT_MS));
  }
}
