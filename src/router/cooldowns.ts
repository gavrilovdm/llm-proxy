import type { Clock } from "../ports.js";
import { resolveOpenAiModel } from "../openai/models.js";
import { MODEL_ALIASES } from "../proxy/openai-adapter.js";

export type Provider = "anthropic" | "openai";

export const USAGE_LIMIT_MS = 60 * 60_000;
export const RATE_LIMIT_MS = 60_000;
export const SIGNED_OUT_MS = 5 * 60_000;

export interface Failure {
  status: number | null;
  retryAfter?: string | null;
  usageLimit?: boolean;
  modelRefused?: boolean;
  model?: string | undefined;
  accountLimit?: boolean;
}

export class Cooldowns {
  private readonly until = new Map<string, number>();

  constructor(private readonly clock: Clock) {}

  observe(provider: Provider, failure: Failure): void {
    if (failure.modelRefused) return;
    if (failure.status === 429) {
      const fallback = failure.usageLimit ? USAGE_LIMIT_MS : RATE_LIMIT_MS;
      const at = this.clock.now() + (retryAfterMs(failure.retryAfter, this.clock.now()) ?? fallback);
      this.hold(failure.model && !failure.accountLimit ? modelKey(provider, failure.model) : provider, at);
    } else if (failure.status === 401) {
      this.hold(provider, this.clock.now() + SIGNED_OUT_MS);
    }
  }

  holdUntil(provider: Provider, at: number, model?: string): void {
    this.hold(model ? modelKey(provider, model) : provider, at);
  }

  cooling(provider: Provider, model?: string): boolean {
    return this.remainingMs(provider, model) > 0;
  }

  remainingMs(provider: Provider, model?: string): number {
    const now = this.clock.now();
    const whole = this.until.get(provider) ?? 0;
    const one = model ? (this.until.get(modelKey(provider, model)) ?? 0) : 0;
    return Math.max(0, Math.max(whole, one) - now);
  }

  private hold(key: string, at: number): void {
    this.until.set(key, Math.max(at, this.until.get(key) ?? 0));
  }
}

function modelKey(provider: Provider, model: string): string {
  const upstream = provider === "openai" ? resolveOpenAiModel(model) : (MODEL_ALIASES[model] ?? model);
  return `${provider}:${upstream}`;
}

export function retryAfterMs(value: string | null | undefined, now: number): number | null {
  if (!value) return null;
  const trimmed = value.trim();
  if (/^\d+$/.test(trimmed)) return Number(trimmed) * 1000;
  const at = Date.parse(trimmed);
  return Number.isNaN(at) ? null : Math.max(0, at - now);
}
