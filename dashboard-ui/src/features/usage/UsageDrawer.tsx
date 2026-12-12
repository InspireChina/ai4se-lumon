import { ChevronDown, ChevronLeft, ChevronRight, X } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { dashboardApi } from "../../app/api";
import { useI18n } from "../../shared/i18n";
import { usageLabels, type Labels } from "./labels";
import { colors, featureNames, metricText, numberText, summarize, type Price, type Totals, type UsageRecord } from "./metrics";

const pageSize = 15;

function duration(ms: number): string {
  if (ms < 1000) return ms + " ms";
  if (ms < 60000) return (ms / 1000).toFixed(1) + " s";
  return Math.floor(ms / 60000) + "m " + Math.floor(ms % 60000 / 1000) + "s";
}

export function TokenBreakdown({ totals }: { totals: Totals }) {
  const { locale } = useI18n();
  const l = usageLabels[locale];
  const count = (number: number) => numberText(totals.measured ? number : null, locale);
  return <dl className="usage-breakdown">
    <div><dt>{l.input}</dt><dd>{count(totals.input)}</dd></div>
    <div><dt>{l.output}</dt><dd>{count(totals.output)}</dd></div>
    <div><dt>{l.cached}</dt><dd>{count(totals.cached)}</dd></div>
    <div><dt>{l.reasoning}</dt><dd>{count(totals.reasoning)}</dd></div>
    {!!totals.writes && <div><dt>{l.writes}</dt><dd>{count(totals.writes)}</dd></div>}
  </dl>;
}

interface DrawerProps {
  title: string;
  rows: UsageRecord[];
  workspaces: Record<string, string>;
  price: Price;
  onClose: () => void;
}

export function UsageDrawer({ title, rows, workspaces, price, onClose }: DrawerProps) {
  const { locale } = useI18n();
  const l = usageLabels[locale];
  const ref = useRef<HTMLDialogElement>(null);
  const list = useRef<HTMLDivElement>(null);
  const [offset, setOffset] = useState(0);
  const [open, setOpen] = useState<number | null>(rows.length === 1 ? 0 : null);
  const totals = summarize(rows);
  useEffect(() => {
    const dialog = ref.current!;
    const trigger = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    if (typeof dialog.showModal === "function") dialog.showModal();
    else dialog.setAttribute("open", "");
    return () => {
      if (dialog.open && typeof dialog.close === "function") dialog.close();
      if (trigger?.isConnected) trigger.focus();
    };
  }, []);

  function changePage(next: number) {
    setOffset(next);
    setOpen(null);
    if (list.current) list.current.scrollTop = 0;
  }

  return <dialog className="usage-drawer" ref={ref} aria-labelledby="usage-drawer-title"
    onCancel={e => { e.preventDefault(); onClose(); }}
    onClick={e => { if (e.target === e.currentTarget) onClose(); }}>
    <div className="usage-drawer-inner">
      <header>
        <div><h3 id="usage-drawer-title">{title}</h3>
          <span>{l.runs} {rows.length} · {metricText(totals, "tokens", locale)} tokens · {l[price]} {metricText(totals, price, locale)}</span>
        </div>
        <button type="button" aria-label={l.close} autoFocus onClick={onClose}><X size={18}/></button>
      </header>
      <div className="usage-drawer-list" ref={list}>
        <TokenBreakdown totals={totals}/>
        {rows.slice(offset, offset + pageSize).map((row, index) => {
          const rowTotals = summarize([row]);
          const expanded = open === index;
          const when = new Date(row.started_at).toLocaleString(locale, { dateStyle: "medium", timeStyle: "medium" });
          const model = [...new Set(row.turns.map(turn => turn.model))].join(", ");
          const status = Object.hasOwn(l, row.status) ? l[row.status as keyof Labels] : row.status;
          const label = [featureNames[row.feature], row.issue_key ?? row.flow_id].filter(Boolean).join(" · ");
          return <div className="usage-entry" key={offset + index}>
            <button className="usage-entry-toggle" type="button" aria-expanded={expanded}
              onClick={() => setOpen(expanded ? null : index)}>
              <i style={{ background: colors[row.feature] }} />
              <span><strong>{label}</strong><small>{workspaces[row.workspace_id]} · {when}</small></span>
              <span><strong>{metricText(rowTotals, "tokens", locale)} tokens</strong>
                <small>{metricText(rowTotals, price, locale)} · {metricText(rowTotals, "speed", locale)}</small></span>
              <ChevronDown size={15}/>
            </button>
            {expanded && <div className="usage-entry-detail">
              <dl className="usage-breakdown">
                <div><dt>{l.model}</dt><dd>{model}</dd></div><div><dt>{l.effort}</dt><dd>{row.effort}</dd></div>
                <div><dt>{l.status}</dt><dd>{status}</dd></div><div><dt>{l.duration}</dt><dd>{duration(row.duration_ms)}</dd></div>
              </dl>
              <TokenBreakdown totals={rowTotals}/>
              <dl className="usage-breakdown">
                <div><dt>{l.hitRate}</dt><dd>{rowTotals.input ? (rowTotals.cached * 100 / rowTotals.input).toFixed(1) + "%" : "—"}</dd></div>
                <div><dt>{l.measured}</dt><dd>{rowTotals.measured}/{rowTotals.turns}</dd></div>
                <div><dt>{l.usd}</dt><dd>{metricText(rowTotals, "usd", locale)}</dd></div>
                <div><dt>{l.credits}</dt><dd>{metricText(rowTotals, "credits", locale)}</dd></div>
              </dl>
              <div className="usage-turns">
                <table>
                  <thead><tr><th>{l.turn}</th><th>{l.input}</th><th>{l.cached}</th><th>{l.output}</th>
                    <th>{l.reasoning}</th><th>{l.modelTime}</th><th>{price === "usd" ? "USD" : "Credits"}</th></tr></thead>
                  <tbody>{row.turns.map((turn, i) => {
                    const turnTotals = summarize([{ ...row, turns: [turn] }]);
                    return <tr key={i} title={turn.model}>
                      <td>{i + 1}</td>
                      {(["input", "cached", "output", "reasoning"] as const).map(key =>
                        <td key={key}>{numberText(turn.tokens?.[key] ?? null, locale)}</td>)}
                      <td>{duration(turn.active_ms)}</td><td>{metricText(turnTotals, price, locale)}</td>
                    </tr>;
                  })}</tbody>
                </table>
              </div>
              <div className="usage-run-id">{l.run} · {row.run_id}</div>
              {row.feature !== "workflow" && <RunSource row={row}/>}
            </div>}
          </div>;
        })}
      </div>
      {rows.length > pageSize && <footer>
        <button type="button" aria-label={l.previous} disabled={!offset} onClick={() => changePage(offset - pageSize)}><ChevronLeft size={16}/></button>
        <span>{offset + 1}–{Math.min(offset + pageSize, rows.length)} / {rows.length}</span>
        <button type="button" aria-label={l.next} disabled={offset + pageSize >= rows.length} onClick={() => changePage(offset + pageSize)}><ChevronRight size={16}/></button>
      </footer>}
    </div>
  </dialog>;
}

async function originalRecord(row: UsageRecord, l: Labels, signal: AbortSignal) {
  const { workspace_id: workspace, run_id: id } = row;
  switch (row.feature) {
    case "agent": {
      const chat = await dashboardApi.getConversation(workspace, id);
      return [{ title: l.question, text: chat.input_text }, { title: l.answer, text: chat.output_text }];
    }
    case "auto-test": {
      const run = await dashboardApi.autoTestRun(workspace, id, signal);
      return [{ title: run.issue_title, text: run.detail },
        ...run.cases.map(item => ({ title: item.case_id + " · " + item.title, text: item.status + " " + item.detail }))];
    }
    case "auto-scan": {
      const scan = (await dashboardApi.listScans(workspace)).find(run => run.run_id === id);
      if (!scan) return [];
      return [{ title: l.findings + " · " + scan.findings.length, text: scan.failures.join("\n") },
        ...scan.findings.map(item => ({ title: item.repository, text: item.title }))];
    }
    case "auto-delivery": {
      const events = await dashboardApi.getDeliveryActivity(workspace, id);
      return events.map(item => ({ title: item.phase, text: item.detail }));
    }
    case "workflow": return [];
  }
}

function RunSource({ row }: { row: UsageRecord }) {
  const { locale } = useI18n();
  const l = usageLabels[locale];
  const [show, setShow] = useState(false);
  const [source, setSource] = useState<Awaited<ReturnType<typeof originalRecord>> | null>(null);
  useEffect(() => {
    if (!show) return;
    const controller = new AbortController();
    void originalRecord(row, l, controller.signal)
      .then(items => { if (!controller.signal.aborted) setSource(items); })
      .catch(() => { if (!controller.signal.aborted) setSource([]); });
    return () => controller.abort();
  }, [show, row, l]);
  return <>
    <button className="usage-link" type="button" aria-expanded={show}
      onClick={() => { setSource(null); setShow(!show); }}>
      {row.feature === "agent" ? l.conversation : l.source}<ChevronDown size={14}/>
    </button>
    {show && <section className="usage-source">
      {!source ? "…" : !source.length ? l.missing : source.map((item, i) =>
        <div key={i}><strong>{item.title}</strong><p>{item.text}</p></div>)}
    </section>}
  </>;
}
