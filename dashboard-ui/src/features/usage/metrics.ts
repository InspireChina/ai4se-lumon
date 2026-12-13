import type { AgentScenario } from "../../shared/types";

export type Feature = AgentScenario;
export const features = ["agent", "auto-scan", "auto-test", "auto-delivery", "workflow"] as const satisfies readonly Feature[];
export type Dimension = "feature" | "workflow" | "model" | "workspace";
export type Price = "usd" | "credits";
export type Metric = "tokens" | Price | "speed" | "runs";

export interface UsageTurn {
  model: string;
  tokens: { input: number; cached: number; output: number; reasoning: number; cache_write: number } | null;
  active_ms: number;
  usd: number | null;
  credits: number | null;
}

export interface UsageRecord {
  workspace_id: string;
  run_id: string;
  feature: Feature;
  flow_id: string | null;
  issue_key: string | null;
  started_at: string;
  duration_ms: number;
  effort: string;
  status: string;
  turns: UsageTurn[];
}

export interface UsagePage {
  workspaces: Record<string, string>;
  records: UsageRecord[];
  before: number | null;
}

export const featureNames: Record<Feature, string> = {
  agent: "Agent", "auto-scan": "Auto Scan", "auto-test": "Auto Test",
  "auto-delivery": "Auto Delivery", workflow: "Workflow",
};

export const colors: Record<Feature, string> = {
  agent: "#9081c6", "auto-scan": "#4d9ab5", "auto-test": "#4aa48e",
  "auto-delivery": "#688bcf", workflow: "#cc788a",
};

export function summarize(rows: UsageRecord[]) {
  let input = 0, output = 0, cached = 0, reasoning = 0, writes = 0, turns = 0, measured = 0;
  let usd = 0, credits = 0, quotedUsd = 0, quotedCredits = 0, timedOutput = 0, timedMs = 0;
  for (const row of rows) {
    for (const turn of row.turns) {
      turns++;
      if (!turn.tokens) continue;
      measured++;
      input += turn.tokens.input;
      output += turn.tokens.output;
      cached += turn.tokens.cached;
      reasoning += turn.tokens.reasoning;
      writes += turn.tokens.cache_write;
      if (turn.usd != null) { usd += turn.usd; quotedUsd++; }
      if (turn.credits != null) { credits += turn.credits; quotedCredits++; }
      if (turn.active_ms > 0) {
        timedOutput += turn.tokens.output;
        timedMs += turn.active_ms;
      }
    }
  }
  return {
    runs: rows.length, turns, measured, quotedUsd, quotedCredits, input, cached, output, reasoning, writes,
    tokens: measured ? input + output : null,
    usd: quotedUsd ? usd : null, credits: quotedCredits ? credits : null,
    speed: timedMs ? timedOutput * 1000 / timedMs : null,
  };
}
export type Totals = ReturnType<typeof summarize>;

export interface Group {
  key: string;
  label: string;
  color: string;
  rows: UsageRecord[];
  totals: Totals;
}

export function groupBy(page: UsagePage, dimension: Dimension): Group[] {
  const groups = new Map<string, Omit<Group, "totals">>();
  function include(key: string, label: string, row: UsageRecord) {
    let group = groups.get(key);
    if (!group) {
      group = { key, label, color: dimension === "feature" ? colors[row.feature] : "var(--accent)", rows: [] };
      groups.set(key, group);
    }
    group.rows.push(row);
  }
  for (const row of page.records) {
    if (dimension === "model") {
      const models = new Set(row.turns.map(turn => turn.model));
      for (const model of models) {
        include(model, model, models.size === 1 ? row : {
          ...row, turns: row.turns.filter(turn => turn.model === model),
        });
      }
    } else if (dimension === "workspace") {
      include(row.workspace_id, page.workspaces[row.workspace_id] ?? row.workspace_id, row);
    } else if (dimension === "workflow" && row.flow_id) {
      include("flow/" + row.flow_id, row.flow_id, row);
    } else {
      include(row.feature, featureNames[row.feature], row);
    }
  }
  return [...groups.values()].map(group => ({ ...group, totals: summarize(group.rows) }))
    .sort((a, b) => (b.totals.tokens ?? -1) - (a.totals.tokens ?? -1));
}

export function dayKey(date: Date): string {
  const part = (n: number) => String(n).padStart(2, "0");
  return date.getFullYear() + "-" + part(date.getMonth() + 1) + "-" + part(date.getDate());
}

export function addDays(date: Date, days: number): Date {
  return new Date(date.getFullYear(), date.getMonth(), date.getDate() + days);
}

export function rangeFor(startDay: string, endDay: string) {
  const start = new Date(startDay + "T00:00:00");
  const end = addDays(new Date(endDay + "T00:00:00"), 1);
  const days = Math.round((end.getTime() - start.getTime()) / 86400000);
  if (!Number.isFinite(days) || days < 1 || days > 366) return null;
  return { start, end, days };
}
export type Range = NonNullable<ReturnType<typeof rangeFor>>;

export function timeline(rows: UsageRecord[], range: Range) {
  const { start, end, days } = range;
  const hourly = days === 1;
  const step = Math.ceil(days / 36);
  const buckets = [];
  for (let cursor = start; cursor < end;) {
    const next = hourly ? new Date(cursor.getTime() + 3600000) : addDays(cursor, step);
    buckets.push({ start: cursor, end: next > end ? end : next, rows: [] as UsageRecord[] });
    cursor = next;
  }
  for (const row of rows) {
    const date = new Date(row.started_at);
    buckets.find(bucket => date >= bucket.start && date < bucket.end)?.rows.push(row);
  }
  return buckets.map(bucket => {
    const parts = features.map(feature => ({
      feature, totals: summarize(bucket.rows.filter(row => row.feature === feature)),
    })).filter(part => part.totals.runs);
    return { ...bucket, totals: summarize(bucket.rows), parts };
  });
}

export function numberText(amount: number | null, locale: string, compact = false): string {
  if (amount === null) return "—";
  const shorten = compact && amount >= 10000;
  return amount.toLocaleString(locale, {
    notation: shorten ? "compact" : "standard", maximumFractionDigits: shorten ? 2 : 0,
  });
}

export function metricText(totals: Totals, key: Metric, locale: string, compact = false): string {
  const amount = totals[key];
  if (amount === null) return "—";
  if (key === "usd" || key === "credits") {
    const priced = key === "usd" ? totals.quotedUsd : totals.quotedCredits;
    const prefix = (priced < totals.turns ? "≥ " : "") + (key === "usd" ? "$" : "");
    if (amount > 0 && amount < 0.0001 && priced === totals.turns) return "<" + prefix + "0.0001";
    return prefix + amount.toLocaleString(locale, {
      minimumFractionDigits: 2, maximumFractionDigits: compact && amount >= 1 ? 2 : 4,
    });
  }
  if (key === "speed") return amount.toLocaleString(locale, { maximumFractionDigits: 1 }) + " t/s";
  const partial = key === "tokens" && totals.measured < totals.turns;
  return (partial ? "≥ " : "") + numberText(amount, locale, compact);
}
