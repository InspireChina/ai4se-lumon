import { useEffect, useMemo, useState } from "react";
import { ArrowUpRight, ChartNoAxesColumn, ChevronRight, Info, RefreshCw } from "lucide-react";
import { dashboardApi } from "../../app/api";
import { useI18n } from "../../shared/i18n";
import { usageLabels } from "./labels";
import {
  addDays, colors, dayKey, featureNames, groupBy, metricText, rangeFor, summarize, timeline,
  type Dimension, type Metric, type Price, type Range, type UsagePage, type UsageRecord,
} from "./metrics";
import { UsageDrawer, TokenBreakdown } from "./UsageDrawer";
import "./usage.css";

type Period = "today" | "week" | "month" | "custom";
interface Selection { label: string; rows: UsageRecord[] }

async function readPage(range: Range, workspaceId: string | null, signal: AbortSignal): Promise<UsagePage> {
  const query = new URLSearchParams({ start: range.start.toISOString(), end: range.end.toISOString() });
  if (workspaceId) query.set("workspace_id", workspaceId);
  const records: UsageRecord[] = [];
  let before = Infinity;
  let page: UsagePage;
  do {
    page = await dashboardApi.getUsage(query, signal);
    records.push(...page.records);
    if (page.before != null) {
      if (page.before >= before) throw new Error("Invalid usage page cursor");
      before = page.before;
      query.set("before", String(before));
    }
  } while (page.before != null && !signal.aborted);
  records.sort((a, b) => b.started_at.localeCompare(a.started_at));
  return { ...page, records };
}

export function UsagePanel({ workspaceId, refreshToken }: {
  workspaceId: string; refreshToken: object;
}): React.JSX.Element {
  const { locale } = useI18n();
  const l = usageLabels[locale];
  const [scope, setScope] = useState<"current" | "all">("all");
  const [period, setPeriod] = useState<Period>("week");
  const [customStart, setCustomStart] = useState(() => dayKey(addDays(new Date(), -6)));
  const [customEnd, setCustomEnd] = useState(() => dayKey(new Date()));
  const [price, setPrice] = useState<Price>("usd");
  const [revision, setRevision] = useState(0);
  const [page, setPage] = useState<UsagePage | null>(null);
  const [failed, setFailed] = useState(false);
  const today = dayKey(new Date());
  const range = useMemo(() => {
    if (period === "custom") return rangeFor(customStart, customEnd);
    const days = { today: 1, week: 7, month: 30 }[period];
    return rangeFor(dayKey(addDays(new Date(today + "T00:00:00"), 1 - days)), today);
  }, [period, today, customStart, customEnd]);

  useEffect(() => {
    setPage(null);
    setFailed(false);
    if (!range) return;
    const controller = new AbortController();
    void readPage(range, scope === "current" ? workspaceId : null, controller.signal)
      .then(next => { if (!controller.signal.aborted) setPage(next); })
      .catch(() => { if (!controller.signal.aborted) setFailed(true); });
    return () => controller.abort();
  }, [range, scope, workspaceId, revision, refreshToken]);

  return <section className="panel usage-panel" aria-labelledby="usage-title">
    <div className="panel-heading">
      <h2 id="usage-title">{l.title}</h2>
      <div className="usage-filters">
        <select aria-label={l.scope} value={scope} onChange={e => setScope(e.target.value as typeof scope)}>
          <option value="all">{l.all}</option><option value="current">{l.current}</option>
        </select>
        <select aria-label={l.range} value={period} onChange={e => setPeriod(e.target.value as Period)}>
          {(["today", "week", "month", "custom"] as const).map(key => <option value={key} key={key}>{l[key]}</option>)}
        </select>
        {period === "custom" && <div className="usage-dates">
          <input type="date" aria-label={l.start} value={customStart} onChange={e => setCustomStart(e.target.value)} />
          <span>–</span>
          <input type="date" aria-label={l.end} value={customEnd} onChange={e => setCustomEnd(e.target.value)} />
        </div>}
        <select aria-label={l.unit} value={price} onChange={e => setPrice(e.target.value as Price)}>
          <option value="usd">USD</option><option value="credits">Credits</option>
        </select>
      </div>
    </div>
    {!range ? <p className="usage-state" role="alert">{l.invalid}</p>
      : failed ? <div className="usage-state" role="alert">{l.unavailable}
        <button type="button" className="usage-link" onClick={() => setRevision(n => n + 1)}><RefreshCw size={14}/>{l.retry}</button>
      </div>
      : !page ? <div className="usage-state" role="status">{l.loading}</div>
      : !page.records.length ? <div className="usage-state">
        <ChartNoAxesColumn size={22}/><div><strong>{l.empty}</strong> {l.emptyHint}</div>
      </div>
      : <UsageReport page={page} range={range} price={price} />}
  </section>;
}

function UsageReport({ page, range, price }: { page: UsagePage; range: Range; price: Price }) {
  const { locale } = useI18n();
  const l = usageLabels[locale];
  const [dimension, setDimension] = useState<Dimension>("feature");
  const [chart, setChart] = useState<Metric>("tokens");
  const metric = chart === "usd" || chart === "credits" ? price : chart;
  const [selection, setSelection] = useState<Selection | null>(null);
  const groups = useMemo(() => groupBy(page, dimension), [page, dimension]);
  const totals = useMemo(() => summarize(page.records), [page]);
  const priced = price === "usd" ? totals.quotedUsd : totals.quotedCredits;
  return <>
    <div className="usage-kpis">
      {(["tokens", price, "speed", "runs"] as const).map(key => (
        <button type="button" key={key} aria-pressed={metric === key} onClick={() => setChart(key)}
          title={l[key] + " · " + metricText(totals, key, locale)}>
          <span>{l[key]}</span><strong>{metricText(totals, key, locale, true)}</strong>
        </button>
      ))}
    </div>
    <div className="usage-body">
      <div className="usage-left">
        <Trend rows={page.records} range={range} metric={metric} onSelect={setSelection}/>
        <TokenBreakdown totals={totals}/>
      </div>
      <div className="usage-right">
        <div className="usage-row-heading">
          <select aria-label={l.by} value={dimension} onChange={e => setDimension(e.target.value as Dimension)}>
            {(["feature", "workflow", "model", "workspace"] as const).map(key => <option value={key} key={key}>{l[key]}</option>)}
          </select>
          <button className="usage-link" type="button" onClick={() => setSelection({ label: l.runs, rows: page.records })}>
            {l.details}<ArrowUpRight size={14}/>
          </button>
        </div>
        <div className="usage-groups">
          <div className="usage-group usage-group-labels">
            <span>{l.share}</span><span>{l.runs}</span><span>Tokens</span><span>{price === "usd" ? "USD" : "Credits"}</span>
            <span>{l.speed}</span>
          </div>
          {groups.map(group => {
            const share = totals.tokens ? (group.totals.tokens ?? 0) * 100 / totals.tokens : 0;
            const percent = totals.tokens && group.totals.tokens != null
              ? (share > 0 && share < 0.1 ? "<0.1%" : share.toFixed(1) + "%")
              : "—";
            return <button type="button" key={group.key} className="usage-group"
              onClick={() => setSelection(group)}>
              <span className="usage-name" title={group.label + " · " + l.share + " " + percent}>
                <span><i style={{ background: group.color }}/><span>{group.label}</span><small>{percent}</small></span>
                <span className="usage-share"><i style={{ width: share + "%", background: group.color }}/></span>
              </span>
              {(["runs", "tokens", price, "speed"] as const).map(key =>
                <span key={key} title={metricText(group.totals, key, locale)}>{metricText(group.totals, key, locale, true)}</span>
              )}
              <ChevronRight size={14} aria-hidden="true"/>
            </button>;
          })}
        </div>
      </div>
    </div>
    <div className="usage-caption">
      <details><summary><Info size={13}/>{l.measured} {totals.measured}/{totals.turns}
        <span>·</span>{l.priced} {priced}/{totals.turns}
        {priced < totals.turns && <em>{l.incomplete}</em>}</summary>
        <p>{l.note} {l.costNote}</p></details>
    </div>
    {selection && <UsageDrawer title={selection.label} rows={selection.rows} workspaces={page.workspaces}
      price={price} onClose={() => setSelection(null)} />}
  </>;
}

function Trend({ rows, range, metric, onSelect }: {
  rows: UsageRecord[]; range: Range; metric: Metric; onSelect: (selection: Selection) => void;
}) {
  const { locale } = useI18n();
  const l = usageLabels[locale];
  const buckets = useMemo(() => timeline(rows, range), [rows, range]);
  const [hover, setHover] = useState<number | null>(null);
  const highest = Math.max(...buckets.map(bucket => bucket.totals[metric] ?? 0));
  const selected = hover === null ? null : buckets[hover];
  const short = (date: Date) => range.days === 1
    ? String(date.getHours()).padStart(2, "0") + ":00"
    : date.toLocaleDateString(locale, { month: "numeric", day: "numeric" });
  const label = (bucket: typeof buckets[number]) => {
    if (range.days <= 36) return short(bucket.start);
    return short(bucket.start) + " – " + short(new Date(bucket.end.getTime() - 1));
  };

  return <div className="usage-trend" role="group" aria-label={l.trend + " · " + l[metric]}>
    <div className="usage-trend-value">
      <span>{selected ? label(selected) : l.trend}</span>
      <strong>{selected ? metricText(selected.totals, metric, locale) : l[metric]}</strong>
    </div>
    <div className="usage-chart" onMouseLeave={() => setHover(null)}>
      {buckets.map((bucket, i) => {
        const amount = bucket.totals[metric];
        const height = highest && amount ? (amount / highest) * 100 : 0;
        const name = label(bucket) + " · " + metricText(bucket.totals, metric, locale);
        const parts = bucket.parts.map(part => featureNames[part.feature] + " · " + metricText(part.totals, metric, locale));
        return <button type="button" key={bucket.start.getTime()} aria-label={name} disabled={!bucket.rows.length}
          title={[name, ...parts].join("\n")} onMouseEnter={() => setHover(i)} onFocus={() => setHover(i)}
          onBlur={() => setHover(null)} onClick={() => onSelect({ label: label(bucket), rows: bucket.rows })}>
          <span className="usage-column" style={{ height: height + "%" }}>
            {metric === "speed" ? <i style={{ flex: 1, background: "var(--accent)" }}/> :
              bucket.parts.map(part => <i key={part.feature} style={{
                flex: part.totals[metric] ?? 0, background: colors[part.feature],
              }}/>)}
          </span>
        </button>;
      })}
    </div>
    <div className="usage-ticks">{[0, Math.floor(buckets.length / 2), buckets.length - 1].map(i =>
      <span key={i}>{short(buckets[i].start)}</span>)}</div>
  </div>;
}
