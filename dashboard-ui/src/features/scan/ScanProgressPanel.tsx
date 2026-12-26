import { Clock3, LoaderCircle, RefreshCw, Square } from "lucide-react";
import { useEffect, useState } from "react";
import { stageDuration } from "../../shared/duration";
import { useI18n } from "../../shared/i18n";
import { WorkflowStage, type StageState } from "../../shared/WorkflowStage";
import type { ScanRun } from "../../shared/types";
import { ScanFailureDetails } from "./ScanFailureDetails";

type ScanStage = "review" | "report" | "publish" | "hooks";

// The worker preserves the scan outcome while delivering the notification.
export function isNotifying(run: ScanRun): boolean {
  const last = run.stage_timings?.at(-1);
  return last?.stage === "feishu" && last.finished_at === null;
}

export function ScanProgressPanel({ run, loading, unavailable, stopping = false, publishing, busy, onRetryPublish, onStop, onRefresh }: {
  run: ScanRun | null;
  loading: boolean;
  unavailable: boolean;
  stopping?: boolean;
  publishing?: boolean;
  busy?: boolean;
  onRetryPublish?: () => void;
  onStop?: () => void;
  onRefresh: () => void;
}): React.JSX.Element {
  const { locale, t } = useI18n();
  const [now, setNow] = useState(Date.now());
  const notifying = run !== null && isNotifying(run);
  const live = run?.state === "running" || notifying;
  const timings = run?.stage_timings ?? [];
  const jiraResults = run?.jira_results ?? [];
  const jiraLinks = run?.state === "running" ? jiraResults.filter((item) => item.jira_url?.startsWith("https://")) : [];
  const stages: ScanStage[] = ["review", "report"];
  const publicationFailed = jiraResults.some((item) => item.status === "failed" || item.status === "unknown")
    || run?.failures.some((message) => message.startsWith("Jira Bugs: "));
  if (timings.some(entry => entry.stage === "publish") || run?.phase === "publish" || jiraResults.length > 0 || publicationFailed) stages.push("publish");
  else if (run?.phase === "hooks") stages.push("hooks");
  const partial = run?.state === "completed_with_failures" && run.phase === "completed";
  const reportFailed = run?.failures.some((message) => message.startsWith("PDF report:"));
  const reviewFailed = run && (run.repositories_failed > 0 || run.failures.some((message) =>
    !message.startsWith("PDF report:") && !message.startsWith("Jira Bugs: ")));
  const failures = { review: reviewFailed, report: reportFailed, publish: publicationFailed, hooks: false };
  const stageIndex = run?.phase === "completed" ? stages.length - 1 : stages.findIndex((stage) => stage === run?.phase);
  const successful = run?.state === "completed" || run?.state === "completed_with_findings";

  useEffect(() => {
    if (!live) return;
    function tick(): void {
      if (document.visibilityState === "visible") setNow(Date.now());
    }
    tick();
    const timer = window.setInterval(tick, 1000);
    return () => window.clearInterval(timer);
  }, [live, run?.run_id, run?.phase, notifying]);

  const labels = {
    review: t("autoScan.stage.review"),
    report: t("autoScan.stage.report"),
    publish: t("autoScan.stage.publish"),
    hooks: t("autoScan.stage.hooks"),
  };
  const currentLabel = notifying ? t("autoScan.stage.feishu") : labels[stages[stageIndex]] ?? run?.phase;

  return <section className="panel scan-progress-panel delivery-progress-panel" aria-label={t("autoScan.progress")}>
    <div className="panel-heading">
      <h2>{t("autoScan.progress")}</h2>
      <div className="panel-actions">
        {run?.can_retry_publish && !live && onRetryPublish && <button className="button button-secondary" type="button" disabled={loading || unavailable || busy} onClick={onRetryPublish}>
          {publishing && <LoaderCircle size={15} className="spin" aria-hidden="true" />}{t(publishing ? "autoScan.publishing" : "autoScan.retryPublish")}
        </button>}
        {live && <span className="status-pill status-live"><Clock3 size={13} aria-hidden="true" />{t("autoDelivery.live")}</span>}
        {run?.state === "running" && <button className="button button-secondary" type="button" onClick={onStop} disabled={loading || unavailable || stopping || run.stopping !== false} title={run.stopping == null ? t("autoScan.stopUnavailable") : undefined}>
          {stopping || run.stopping ? <LoaderCircle size={15} className="spin" aria-hidden="true" /> : <Square size={15} aria-hidden="true" />}{t(stopping || run.stopping ? "autoScan.stopping" : "autoScan.stop")}
        </button>}
        <button className="button button-secondary" type="button" disabled={loading || publishing} onClick={onRefresh}><RefreshCw size={15} aria-hidden="true" />{t("overview.refresh")}</button>
      </div>
    </div>
    {loading ? <div className="loading-inline" role="status"><LoaderCircle size={18} className="spin" />{t("autoScan.loadingHistory")}</div>
      : unavailable ? <p className="delivery-empty" role="status">{t("autoScan.progressUnavailable")}</p>
      : run ? <div className="delivery-progress-body">
        <div className="delivery-facts">
          <div><span>{t("autoScan.status")}</span><ScanStatus run={run} /></div>
          <div><span>{t("autoScan.currentStage")}</span><strong>{!notifying && run.phase === "completed" ? t("autoScan.completed") : currentLabel}</strong></div>
          <div><span>{t("overview.repositories")}</span><strong>{run.repositories_scanned}</strong></div>
          <div><span>{t("autoScan.findings")}</span><strong>{run.findings.length}</strong></div>
          <div><span>{t("autoScan.started")}</span><strong>{new Date(run.started_at).toLocaleString(locale, { year: "numeric", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" })}</strong></div>
          <div><span>{t("autoScan.duration")}</span><strong className="scan-progress-duration">{scanDuration(run, now)}</strong></div>
        </div>
        <ol className="delivery-stages scan-stages" aria-label={t("autoScan.stages")}>
          {stages.map((stage, index) => {
            const active = !successful && !partial && index === stageIndex;
            let state: StageState = "pending";
            if (partial) state = failures[stage] ? "failed" : "complete";
            else if (successful || index < stageIndex) state = "complete";
            else if (active && run.state === "running") state = "running";
            else if (active && run.state === "stopped") state = "stopped";
            else if (active && (run.state === "failed" || run.state === "completed_with_failures")) state = "failed";
            else if (active) state = "unknown";
            const timing = timings.find(entry => entry.stage === stage);
            const elapsed = state === "pending" ? undefined
              : stageDuration(timing, state === "running" ? now : undefined, t("autoScan.stage.notRecorded"));
            return <WorkflowStage key={stage} label={labels[stage]} current={active && !notifying} state={state} duration={elapsed} />;
          })}
          <FeishuStage run={run} liveNow={notifying ? now : undefined} />
        </ol>
        {jiraLinks.length > 0 && <p className="scan-jira-links">
          <span>Jira</span>
          {jiraLinks.map((item) => <a key={`${item.repository}:${item.finding_id}`} href={item.jira_url ?? undefined} target="_blank" rel="noreferrer" title={item.detail}>{item.jira_key}</a>)}
        </p>}
        <ScanFailureDetails key={run.run_id} run={run} expanded />
      </div> : <p className="delivery-empty">{t("autoScan.noHistory")}</p>}
  </section>;
}

// Feishu can report a failed scan, and sending can fail after a successful scan.
// Only the notification receipt confirms the outcome.
function feishuOutcome(run: ScanRun) {
  const receipt = [...run.hook_results].reverse().find((entry) => entry.startsWith("notification: "));
  if (receipt === "notification: sent") return "sent";
  if (receipt?.startsWith("notification: failed:")) return "failed";
  if (receipt?.startsWith("notification: skipped:") || run.state === "stopped") return "skipped";
  return run.state === "running" ? "pending" : "unknown";
}

function FeishuStage({ run, liveNow }: { run: ScanRun; liveNow?: number }): React.JSX.Element {
  const { t } = useI18n();
  const label = t("autoScan.stage.feishu");
  const timing = run.stage_timings?.find(entry => entry.stage === "feishu");
  const elapsed = stageDuration(timing, liveNow, t("autoScan.stage.notRecorded"));
  if (liveNow !== undefined) return <WorkflowStage state="running" current label={label} duration={elapsed} />;
  const outcome = feishuOutcome(run);
  switch (outcome) {
    case "sent": return <WorkflowStage state="complete" label={label} hint={t("autoScan.completed")} duration={elapsed} />;
    case "failed": return <WorkflowStage state="failed" label={t("autoScan.feishuFailed")} duration={elapsed} />;
    case "skipped": return <WorkflowStage state="skipped" label={t("autoScan.feishuSkipped")} />;
    case "unknown": return <WorkflowStage state="unknown" label={label} duration={elapsed} />;
    case "pending": return <WorkflowStage state="pending" label={label} />;
  }
}

export function ScanStatus({ run }: { run: ScanRun }): React.JSX.Element {
  const { t } = useI18n();
  const tone = run.state === "running" ? "status-live" : run.state === "completed" ? "status-ready" : run.state === "failed" ? "status-danger" : run.state === "stopped" ? "status-neutral" : "status-warning";
  const labels: Record<string, string> = {
    running: t("autoScan.running"), completed: t("autoScan.completed"),
    completed_with_findings: t("autoScan.completed_with_findings"),
    completed_with_failures: t("autoScan.completed_with_failures"), failed: t("autoScan.failed"), stopped: t("autoScan.stopped"),
  };
  return <span className={`status-pill ${tone}`} title={run.failures.join("\n") || undefined}>{run.state === "running" && run.stopping ? t("autoScan.stopping") : labels[run.state] ?? run.state}</span>;
}

function scanDuration(run: ScanRun, now: number): string {
  const elapsed = Math.floor((now - Date.parse(run.started_at)) / 1000);
  const seconds = run.state === "running" || isNotifying(run) ? Math.max(0, elapsed) : run.duration_seconds;
  return seconds === null || !Number.isFinite(seconds) ? "—" : `${Math.floor(seconds / 60)}m${seconds % 60}s`;
}
