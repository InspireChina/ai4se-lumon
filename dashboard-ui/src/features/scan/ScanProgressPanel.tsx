import { AlertCircle, Check, CircleHelp, Clock3, LoaderCircle, Minus, RefreshCw, Square } from "lucide-react";
import { useEffect, useState } from "react";
import { useI18n } from "../../shared/i18n";
import type { ScanRun } from "../../shared/types";
import { ScanFailureDetails } from "./ScanFailureDetails";

type ScanStage = "review" | "report" | "publish" | "hooks";

export function ScanProgressPanel({ run, loading, unavailable, stopping = false, onStop, onRefresh }: {
  run: ScanRun | null;
  loading: boolean;
  unavailable: boolean;
  stopping?: boolean;
  onStop?: () => void;
  onRefresh: () => void;
}): React.JSX.Element {
  const { locale, t } = useI18n();
  const [now, setNow] = useState(Date.now());
  const live = run?.state === "running";
  const jiraResults = run?.jira_results ?? [];
  const jiraLinks = jiraResults.filter((item) => item.jira_url);
  const stages: ScanStage[] = ["review", "report"];
  if (run?.phase === "publish" || jiraResults.length > 0) stages.push("publish");
  else if (run?.phase === "hooks") stages.push("hooks");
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
  }, [live, run?.run_id]);

  const labels = {
    review: t("autoScan.stage.review"),
    report: t("autoScan.stage.report"),
    publish: t("autoScan.stage.publish"),
    hooks: t("autoScan.stage.hooks"),
  };

  return <section className="panel scan-progress-panel delivery-progress-panel" aria-label={t("autoScan.progress")}>
    <div className="panel-heading">
      <h2>{t("autoScan.progress")}</h2>
      <div className="panel-actions">
        {live && <span className="status-pill status-live"><Clock3 size={13} aria-hidden="true" />{t("autoDelivery.live")}</span>}
        {live && <button className="button button-secondary" type="button" onClick={onStop} disabled={loading || unavailable || stopping || run.stopping !== false} title={run.stopping == null ? t("autoScan.stopUnavailable") : undefined}>
          {stopping || run.stopping ? <LoaderCircle size={15} className="spin" aria-hidden="true" /> : <Square size={15} aria-hidden="true" />}{t(stopping || run.stopping ? "autoScan.stopping" : "autoScan.stop")}
        </button>}
        <button className="button button-secondary" type="button" disabled={loading} onClick={onRefresh}><RefreshCw size={15} aria-hidden="true" />{t("overview.refresh")}</button>
      </div>
    </div>
    {loading ? <div className="loading-inline" role="status"><LoaderCircle size={18} className="spin" />{t("autoScan.loadingHistory")}</div>
      : unavailable ? <p className="delivery-empty" role="status">{t("autoScan.progressUnavailable")}</p>
      : run ? <div className="delivery-progress-body">
        <div className="delivery-facts">
          <div><span>{t("autoScan.status")}</span><ScanStatus run={run} /></div>
          <div><span>{t("autoScan.currentStage")}</span><strong>{successful ? t("autoScan.completed") : labels[stages[stageIndex]] ?? run.phase}</strong></div>
          <div><span>{t("overview.repositories")}</span><strong>{run.repositories_scanned}</strong></div>
          <div><span>{t("autoScan.findings")}</span><strong>{run.findings.length}</strong></div>
          <div><span>{t("autoScan.started")}</span><strong>{new Date(run.started_at).toLocaleString(locale, { year: "numeric", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" })}</strong></div>
          <div><span>{t("autoScan.duration")}</span><strong className="scan-progress-duration">{scanDuration(run, now)}</strong></div>
        </div>
        <ol className={`delivery-stages scan-stages ${stages.length === 3 ? "has-publication" : ""}`} aria-label={t("autoScan.stages")}>
          {stages.map((stage, index) => {
            const complete = successful || index < stageIndex;
            const active = index === stageIndex && !successful;
            const running = active && live;
            const failed = active && (run.state === "failed" || run.state === "completed_with_failures");
            return <li key={stage} className={complete ? "is-complete" : active ? `is-active ${running ? "is-running" : ""} ${failed ? "is-failed" : ""}` : ""} aria-current={active ? "step" : undefined}>
              <span className="delivery-stage-marker">{complete ? <Check size={13} aria-hidden="true" /> : running ? <LoaderCircle size={13} className="spin" aria-hidden="true" /> : active && run.state === "stopped" ? <Square size={13} aria-hidden="true" /> : active && !live ? <AlertCircle size={13} aria-hidden="true" /> : index + 1}</span>
              <span>{labels[stage]}</span>
            </li>;
          })}
          <FeishuStage run={run} step={stages.length + 1} />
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

function FeishuStage({ run, step }: { run: ScanRun; step: number }): React.JSX.Element {
  const { t } = useI18n();
  const label = t("autoScan.stage.feishu");
  const { Icon, className, text, hint } = {
    pending: { Icon: null, className: "", text: label, hint: undefined },
    sent: { Icon: Check, className: "is-complete", text: label, hint: t("autoScan.completed") },
    failed: { Icon: AlertCircle, className: "is-failed", text: t("autoScan.feishuFailed"), hint: undefined },
    skipped: { Icon: Minus, className: "is-skipped", text: t("autoScan.feishuSkipped"), hint: undefined },
    unknown: { Icon: CircleHelp, className: "is-unknown", text: label, hint: t("autoScan.notRecorded") },
  }[feishuOutcome(run)];

  return <li className={className} title={hint}>
    <span className="delivery-stage-marker">{Icon ? <Icon size={13} aria-hidden="true" /> : step}</span>
    <span>{text}{hint && <span className="sr-only"> {hint}</span>}</span>
  </li>;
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
  const seconds = run.state === "running" ? Math.max(0, elapsed) : run.duration_seconds;
  return seconds === null || !Number.isFinite(seconds) ? "—" : `${Math.floor(seconds / 60)}m${seconds % 60}s`;
}
