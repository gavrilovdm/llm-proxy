import type { UsageRecord } from "../ports.js";

/** What the dashboard page draws; computed here so the page stays a view. */
export interface UsageSummary {
  from: number;
  to: number;
  bucketMs: number;
  totals: Totals;
  /** One row per project + model, busiest first. */
  breakdown: (Totals & { project: string; model: string })[];
  /** Token totals per time bucket and project, for the chart. */
  buckets: { start: number; byProject: Record<string, { input: number; output: number; calls: number }> }[];
  projects: string[];
  routing: RoutingRow[];
  classifier: ClassifierRow[];
  recent: UsageRecord[];
}

export interface RoutingRow extends Totals {
  profile: string;
  tier: string | null;
  model: string;
  afterSkip: number;
}

export interface ClassifierRow extends Totals {
  profile: string;
  mode: string;
  high: number;
  unrated: number;
}

export interface Totals {
  calls: number;
  errors: number;
  input: number;
  output: number;
  cacheRead: number;
  cacheWrite: number;
  p50Ms: number;
  p95Ms: number;
}

const HOUR = 3_600_000;
const RECENT = 20;

export function summarize(records: UsageRecord[], from: number, to: number): UsageSummary {
  const inRange = records.filter((r) => r.at >= from && r.at <= to);
  // Hours for a day or two, days beyond that: keeps the chart at 24–90 bars.
  const bucketMs = to - from <= 2 * 24 * HOUR ? HOUR : 24 * HOUR;
  const first = Math.floor(from / bucketMs) * bucketMs;

  const buckets: UsageSummary["buckets"] = [];
  for (let start = first; start < to; start += bucketMs) buckets.push({ start, byProject: {} });
  for (const r of inRange) {
    // A call at exactly `to` belongs to the last bucket, not a new one.
    const bucket = buckets[Math.min(buckets.length - 1, Math.floor((r.at - first) / bucketMs))];
    if (!bucket) continue;
    const cell = (bucket.byProject[r.project] ??= { input: 0, output: 0, calls: 0 });
    cell.input += r.input + r.cacheRead + r.cacheWrite;
    cell.output += r.output;
    cell.calls += 1;
  }

  const breakdown = groupBy(inRange, (r) => ({ project: r.project, model: r.model }))
    .map(({ key, rows }) => ({ ...key, ...totals(rows) }))
    .sort((a, b) => b.input + b.output - (a.input + a.output));

  const projectTokens = new Map<string, number>();
  for (const row of breakdown) {
    projectTokens.set(row.project, (projectTokens.get(row.project) ?? 0) + row.input + row.output);
  }

  return {
    from,
    to,
    bucketMs,
    totals: totals(inRange),
    breakdown,
    buckets,
    projects: [...projectTokens.entries()].sort((a, b) => b[1] - a[1]).map(([p]) => p),
    routing: routingRows(inRange),
    classifier: classifierRows(inRange),
    recent: inRange.slice(-RECENT).reverse(),
  };
}

function routingRows(records: UsageRecord[]): RoutingRow[] {
  const routed = records.filter((r) => r.profile !== undefined && !r.classifier);
  return groupBy(routed, (r) => ({ profile: r.profile ?? "", tier: r.tier ?? null, model: r.model }))
    .map(({ key, rows }) => ({ ...key, ...totals(rows), afterSkip: rows.filter((r) => r.skipped?.length).length }))
    .sort((a, b) => a.profile.localeCompare(b.profile) || b.calls - a.calls);
}

function classifierRows(records: UsageRecord[]): ClassifierRow[] {
  return groupBy(records.filter((r) => r.classifier), (r) => ({ profile: r.profile ?? "", mode: r.classifier ?? "" }))
    .map(({ key, rows }) => ({
      ...key,
      ...totals(rows),
      high: rows.filter((r) => r.tier === "high").length,
      unrated: rows.filter((r) => r.ok && !r.rating).length,
    }))
    .sort((a, b) => a.profile.localeCompare(b.profile) || a.mode.localeCompare(b.mode));
}

function groupBy<K>(records: UsageRecord[], keyOf: (r: UsageRecord) => K): { key: K; rows: UsageRecord[] }[] {
  const groups = new Map<string, { key: K; rows: UsageRecord[] }>();
  for (const r of records) {
    const key = keyOf(r);
    const id = JSON.stringify(key);
    const group = groups.get(id) ?? { key, rows: [] };
    group.rows.push(r);
    groups.set(id, group);
  }
  return [...groups.values()];
}

function totals(rows: UsageRecord[]): Totals {
  const ok = rows.filter((r) => r.ok).map((r) => r.durationMs).sort((a, b) => a - b);
  return {
    calls: rows.length,
    errors: rows.filter((r) => !r.ok).length,
    input: sum(rows, (r) => r.input),
    output: sum(rows, (r) => r.output),
    cacheRead: sum(rows, (r) => r.cacheRead),
    cacheWrite: sum(rows, (r) => r.cacheWrite),
    p50Ms: percentile(ok, 0.5),
    p95Ms: percentile(ok, 0.95),
  };
}

function sum(rows: UsageRecord[], pick: (r: UsageRecord) => number): number {
  return rows.reduce((n, r) => n + pick(r), 0);
}

function percentile(sorted: number[], q: number): number {
  if (sorted.length === 0) return 0;
  return sorted[Math.max(0, Math.ceil(q * sorted.length) - 1)] ?? 0;
}
