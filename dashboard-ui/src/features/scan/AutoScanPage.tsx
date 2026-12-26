import { SectionTabs } from "../../shared/SectionTabs";
import { FileText, History, ListChecks, LoaderCircle, Play } from "lucide-react";
import { useEffect, useState } from "react";
import { ApiError, dashboardApi } from "../../app/api";
import { DashboardIcon } from "../../shared/DashboardIcon";
import { useI18n } from "../../shared/i18n";
import type { ScanRun } from "../../shared/types";
import { ScanFindingsPanel } from "./ScanFindingsPanel";
import { isNotifying, ScanProgressPanel, ScanStatus } from "./ScanProgressPanel";

interface AutoScanPageProps {
  workspaceId: string;
  onSettings?: () => void;
  onError: (message: string | null) => void;
}

export function AutoScanPage({
  workspaceId,
  onSettings,
  onError,
}: AutoScanPageProps): React.JSX.Element {
  const { formatDate, t } = useI18n();
  const [tab, setTab] = useState<"issues" | "history">("issues");
  const [runs, setRuns] = useState<ScanRun[]>([]);
  const [starting, setStarting] = useState(false);
  const [publishing, setPublishing] = useState<string | null>(null);
  const [stopping, setStopping] = useState<string | null>(null);
  const [historyLoading, setHistoryLoading] = useState(true);
  const [historyUnavailable, setHistoryUnavailable] = useState(false);
  const [historyPage, setHistoryPage] = useState(0);
  const [refresh, setRefresh] = useState(0);
  const pageSize = 10;

  useEffect(() => {
    let cancelled = false;
    setHistoryLoading(true);
    setHistoryUnavailable(false);
    dashboardApi.listScans(workspaceId)
      .then((next) => {
        if (!cancelled) {
          setRuns(next);
          setHistoryPage(0);
        }
      })
      .catch((reason: unknown) => {
        if (!cancelled) {
          setHistoryUnavailable(true);
          onError(reason instanceof ApiError ? reason.message : t("app.dashboardRequestFailed"));
        }
      })
      .finally(() => { if (!cancelled) setHistoryLoading(false); });
    return () => { cancelled = true; };
  }, [onError, t, workspaceId, refresh]);

  const sortedRuns = [...runs].sort((a, b) => b.started_at.localeCompare(a.started_at));
  const active = sortedRuns.find((run) => run.state === "running" || isNotifying(run));
  const hasRunningScan = active !== undefined;
  const current = active ?? sortedRuns[0] ?? null;
  useEffect(() => {
    let cancelled = false;
    if (publishing) return;
    let inFlight = false;
    const timer = window.setInterval(() => {
      if (inFlight || document.visibilityState !== "visible") return;
      inFlight = true;
      dashboardApi.listScans(workspaceId)
        .then((next) => {
          if (!cancelled) {
            setRuns(next);
            setHistoryUnavailable(false);
          }
        })
        .catch((reason: unknown) => {
          if (!cancelled) {
            setHistoryUnavailable(true);
            onError(reason instanceof ApiError ? reason.message : t("app.dashboardRequestFailed"));
          }
        })
        .finally(() => { inFlight = false; });
    }, hasRunningScan || starting ? 3000 : 15000);
    return () => { cancelled = true; window.clearInterval(timer); };
  }, [hasRunningScan, starting, publishing, onError, t, workspaceId]);

  const pageCount = Math.ceil(runs.length / pageSize);
  const visibleRuns = runs.slice(historyPage * pageSize, (historyPage + 1) * pageSize);

  async function startScan(): Promise<void> {
    if (!window.confirm(t("autoScan.startConfirm"))) return;
    setStarting(true);
    onError(null);
    try {
      const next = await dashboardApi.startScan(workspaceId);
      setRuns((history) => {
        // A poll can observe a later phase before the start response arrives.
        if (next.state === "running" && history.some((run) => run.run_id === next.run_id)) return history;
        return [next, ...history.filter((run) => run.run_id !== next.run_id)];
      });
      setHistoryPage(0);
    } catch (reason: unknown) {
      onError(reason instanceof ApiError ? reason.message : t("app.dashboardRequestFailed"));
    } finally {
      setStarting(false);
    }
  }

  async function stopScan(run: ScanRun): Promise<void> {
    if (stopping || run.stopping !== false || !window.confirm(t("autoScan.stopConfirm"))) return;
    setStopping(run.run_id);
    onError(null);
    try {
      await dashboardApi.stopScan(workspaceId, run.run_id);
      setRuns((current) => current.map((item) => item.run_id === run.run_id ? { ...item, stopping: true } : item));
    } catch (reason: unknown) {
      onError(reason instanceof ApiError ? reason.message : t("app.dashboardRequestFailed"));
    } finally {
      setStopping(null);
    }
  }

  async function retryPublish(run: ScanRun): Promise<void> {
    if (publishing || hasRunningScan || !window.confirm(t("autoScan.retryPublishConfirm"))) return;
    setPublishing(run.run_id);
    onError(null);
    try {
      const published = await dashboardApi.retryScanPublish(workspaceId, run.run_id);
      setRuns((history) => history.map((entry) => entry.run_id === run.run_id ? published : entry));
    } catch (reason: unknown) {
      onError(reason instanceof ApiError ? reason.message : t("app.dashboardRequestFailed"));
    } finally {
      setPublishing(null);
    }
  }

  const issues = <ScanFindingsPanel runs={runs} loading={historyLoading} unavailable={historyUnavailable} onIgnore={async (runId, findingIndex) => {
    const next = await dashboardApi.ignoreScanFinding(workspaceId, runId, findingIndex);
    setRuns(next);
  }} onUnignore={async (runId, findingIndex) => {
    setRuns(await dashboardApi.ignoreScanFinding(workspaceId, runId, findingIndex, false));
  }} />;

  const history = <section className="panel scan-history-panel">
    <h2 className="sr-only">{t("autoScan.historyTitle")}</h2>
    {historyLoading ? <div className="loading-inline"><LoaderCircle size={18} className="spin" />{t("autoScan.loadingHistory")}</div> : (
      <div className="table-scroll scan-history-scroll" tabIndex={0} role="region" aria-label={t("autoScan.historyTitle")}>
        <table className="scan-history-table">
          <thead><tr><th>{t("autoScan.started")}</th><th>{t("autoScan.status")}</th><th>{t("autoScan.findings")}</th><th>{t("autoScan.duration")}</th><th>{t("autoScan.artifacts")}</th></tr></thead>
          <tbody>
            {runs.length ? visibleRuns.map((run) => <tr key={run.run_id}>
              <td><span className="mono">{formatDate(run.started_at)}</span></td>
              <td><ScanStatus run={run} /></td>
              <td><SeverityBreakdown findings={run.findings} /></td>
              <td>{run.duration_seconds === null ? "—" : `${Math.floor(run.duration_seconds / 60)}m${run.duration_seconds % 60}s`}</td>
              <td className="scan-artifacts">
                {run.html_available && <a href={`/api/workspaces/${workspaceId}/scans/${encodeURIComponent(run.run_id)}/artifacts/html`} target="_blank" rel="noreferrer"><FileText size={14} />HTML</a>}
                {run.pdf_available && <a href={`/api/workspaces/${workspaceId}/scans/${encodeURIComponent(run.run_id)}/artifacts/pdf`} target="_blank" rel="noreferrer"><FileText size={14} />PDF</a>}
                {run.can_retry_publish && run !== current && <button type="button" className="button button-secondary" disabled={starting || hasRunningScan || !!publishing} onClick={() => void retryPublish(run)}>
                  {t(publishing === run.run_id ? "autoScan.publishing" : "autoScan.retryPublish")}
                </button>}
                {!run.html_available && !run.pdf_available && (!run.can_retry_publish || run === current) && "—"}
              </td>
            </tr>) : <tr><td colSpan={5} className="empty-table">{t("autoScan.noHistory")}</td></tr>}
          </tbody>
        </table>
      </div>
    )}
    {pageCount > 1 && <div className="scan-history-pagination">
      <button className="button button-secondary" type="button" disabled={historyPage === 0} onClick={() => setHistoryPage((page) => page - 1)}>{t("autoScan.previous")}</button>
      <span className="muted">{t("autoScan.pageOf", { current: historyPage + 1, total: pageCount })}</span>
      <button className="button button-secondary" type="button" disabled={historyPage >= pageCount - 1} onClick={() => setHistoryPage((page) => page + 1)}>{t("autoScan.next")}</button>
    </div>}
  </section>;

  return (
    <div className="page-stack automation-page">
      <div className="automation-heading">
        <div className="page-heading"><h1>{t("autoScan.title")}</h1></div>
        <div className="panel-actions">
          {onSettings && <button className="button button-secondary" type="button" onClick={onSettings}>
            <DashboardIcon name="settings" size={16} />{t("app.settings")}
          </button>}
          <button className="button button-primary scan-start" type="button" onClick={() => void startScan()} disabled={starting || hasRunningScan || !!publishing}>
            {starting ? <LoaderCircle size={15} className="spin" /> : <Play size={15} />}{t("autoScan.start")}
          </button>
        </div>
      </div>

      <ScanProgressPanel run={current} publishing={publishing === current?.run_id} busy={starting || !!publishing} onRetryPublish={() => { if (current) void retryPublish(current); }} loading={historyLoading} unavailable={historyUnavailable} stopping={stopping === current?.run_id} onStop={() => { if (current) void stopScan(current); }} onRefresh={() => setRefresh((value) => value + 1)} />
      <SectionTabs<"issues" | "history"> label={t("autoScan.title")} selected={tab} onChange={setTab} items={[
        { id: "issues", label: t("autoScan.issuesTitle"), icon: ListChecks, content: issues },
        { id: "history", label: t("autoScan.historyTitle"), icon: History, count: runs.length, content: history },
      ]} />
    </div>
  );
}

function SeverityBreakdown({ findings }: { findings: ScanRun["findings"] }): React.JSX.Element {
  const { t } = useI18n();
  const levels = [
    ["High", t("autoScan.high"), "high"],
    ["Medium", t("autoScan.medium"), "medium"],
    ["Low", t("autoScan.low"), "low"],
  ] as const;
  const present = levels.map(([severity, label, tone]) => ({
    label,
    tone,
    count: findings.filter((finding) => finding.severity === severity).length,
  })).filter(({ count }) => count > 0);

  return present.length ? <span className="scan-severity-breakdown">
    {present.map(({ label, tone, count }) => <span className={`scan-severity scan-severity-${tone}`} key={tone}>{label}: {count}</span>)}
  </span> : <>—</>;
}
