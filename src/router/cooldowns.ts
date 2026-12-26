import type { Clock } from "../ports.js";

export type Provider = "anthropic" | "openai";

export const USAGE_LIMIT_MS = 60 * 60_000;
export const RATE_LIMIT_MS = 60_000;
export const SIGNED_OUT_MS = 5 * 60_000;

export interface Failure {
  status: number | null;
  retryAfter?: string | null;
  usageLimit?: boolean;
  modelRefused?: boolean;
}

export class Cooldowns {
  private readonly until = new Map<Provider, number>();

  constructor(private readonly clock: Clock) {}

  observe(provider: Provider, failure: Failure): void {
    if (failure.modelRefused) return;
    if (failure.status === 429) {
      const fallback = failure.usageLimit ? USAGE_LIMIT_MS : RATE_LIMIT_MS;
      this.hold(provider, this.clock.now() + (retryAfterMs(failure.retryAfter, this.clock.now()) ?? fallback));
    } else if (failure.status === 401) {
      this.hold(provider, this.clock.now() + SIGNED_OUT_MS);
    }
  }

  holdUntil(provider: Provider, at: number): void {
    this.hold(provider, at);
  }

  cooling(provider: Provider): boolean {
    return (this.until.get(provider) ?? 0) > this.clock.now();
  }

  remainingMs(provider: Provider): number {
    return Math.max(0, (this.until.get(provider) ?? 0) - this.clock.now());
  }

  private hold(provider: Provider, at: number): void {
    this.until.set(provider, Math.max(at, this.until.get(provider) ?? 0));
  }
}

export function retryAfterMs(value: string | null | undefined, now: number): number | null {
  if (!value) return null;
  const trimmed = value.trim();
  if (/^\d+$/.test(trimmed)) return Number(trimmed) * 1000;
  const at = Date.parse(trimmed);
  return Number.isNaN(at) ? null : Math.max(0, at - now);
}
