import { Terminal, X } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { dashboardApi } from "../../app/api";
import { useI18n } from "../../shared/i18n";
import type { AutoTestCaseDetail, AutoTestRun, AutoTestRunDetail } from "../../shared/types";
import { testTargetLabel } from "../settings/platformLabels";
import type { Copy } from "./autoTestLabels";

export function Diagnostics({ workspaceId, run, detail, item, copy, error }: {
  workspaceId: string; run: AutoTestRun; detail?: AutoTestRunDetail; item?: AutoTestCaseDetail;
  copy: Copy; error?: string;
}): React.JSX.Element {
  const { t } = useI18n();
  const dialog = useRef<HTMLDialogElement>(null);
  const opener = useRef<HTMLButtonElement>(null);
  const [open, setOpen] = useState(false);
  useEffect(() => {
    const panel = dialog.current;
    if (!panel || !open) return;
    if (panel.showModal) panel.showModal();
    else panel.setAttribute("open", "");
    return () => {
      if (panel.open) panel.close?.();
      opener.current?.focus();
    };
  }, [open]);
  const diagnostics = new Set([error, item ? item.detail : run.detail, run.jira.detail]);
  return <div className="auto-test-diagnostics">
    <button type="button" className="auto-test-disclosure" ref={opener} aria-haspopup="dialog" onClick={() => setOpen(true)}>
      <Terminal size={15} aria-hidden="true" />{copy.diagnostics}
    </button>
    {open && <dialog className="auto-test-preview auto-test-drawer" ref={dialog} aria-labelledby="auto-test-diag-title"
      onCancel={event => { event.preventDefault(); setOpen(false); }}
      onClick={event => { if (event.target === event.currentTarget) setOpen(false); }}>
      <header className="auto-test-preview-header">
        <h2 id="auto-test-diag-title">{copy.diagnostics}</h2>
        <button type="button" className="auto-test-file-action" aria-label={t("app.close")} autoFocus onClick={() => setOpen(false)}>
          <X size={18} aria-hidden="true" />
        </button>
      </header>
      <div className="auto-test-drawer-body" tabIndex={0}>
        <h3>{item ? item.case_id + " · " + item.title : run.issue_key}</h3>
        {[...diagnostics].map(text => text && <pre key={text}>{text}</pre>)}
        {item && <CaseDiagnostics item={item} copy={copy} />}
        {detail?.blocked_origins?.length ? <>
          <h3>{copy.blockedOrigins}</h3>
          {detail.blocked_origins.map(origin => <p key={origin}>{origin}</p>)}
        </> : null}
        {detail && (detail.model_name || detail.revisions.length > 0 || Object.keys(detail.builds).length > 0) && <>
          <h3>{copy.provenance}</h3>
          {detail.model_name && <p>{copy.model} · {detail.model_name}</p>}
          {detail.revisions.map(rev => <p key={rev.repository}>{rev.repository}@{rev.branch} ({rev.sha.slice(0, 8)})</p>)}
          {Object.entries(detail.builds).map(([platform, build]) => <p key={platform}>{platform} · {build}</p>)}
        </>}
        {run.has_log && <>
          <h3>{copy.log}</h3>
          <RunLog workspaceId={workspaceId} runId={run.run_id} active={run.status === "running"} copy={copy} />
        </>}
      </div>
    </dialog>}
  </div>;
}

function setupText(text: string): string {
  return /^[-–—]$/.test(text.trim()) ? "" : text.trim();
}

function CaseDiagnostics({ item, copy }: { item: AutoTestCaseDetail; copy: Copy }): React.JSX.Element {
  const { locale } = useI18n();
  const verdict = item.status === "passed" || item.status === "failed";
  return <>
    {item.observations.length > 0 && <section className="auto-test-observations">
      <h3>{copy.observed}</h3>
      {item.observations.map((entry, i) => <div key={i}>
        <strong>{testTargetLabel(entry.platform, entry.target, locale)}</strong>
        {verdict && <span className={entry.matched ? "is-matched" : "is-unmatched"}>
          {entry.matched ? copy.matched : copy.unmatched}
        </span>}
        {entry.expected && entry.expected !== item.expected && <p>{copy.expected} · {entry.expected}</p>}
        <pre>{entry.actual}</pre>
      </div>)}
    </section>}
    {!!item.capability_checks?.length && <section><h3>{copy.capabilityChecks}</h3>
      {item.capability_checks.map((check, i) => <p key={i}>{check}</p>)}</section>}
    {setupText(item.preconditions) && <section><h3>{copy.preconditions}</h3><p>{item.preconditions}</p></section>}
    {setupText(item.test_data) && <section className="auto-test-case-data"><h3>{copy.testData}</h3><p>{item.test_data}</p></section>}
  </>;
}

function RunLog({ workspaceId, runId, active, copy }: {
  workspaceId: string; runId: string; active: boolean; copy: Copy;
}): React.JSX.Element {
  const [content, setContent] = useState<string>();
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    let refreshing = false;
    async function refresh(): Promise<void> {
      if (refreshing) return;
      refreshing = true;
      try {
        const log = await dashboardApi.autoTestLog(workspaceId, runId, controller.signal);
        if (!controller.signal.aborted) { setContent(log); setFailed(false); }
      } catch {
        if (!controller.signal.aborted) setFailed(true);
      } finally {
        refreshing = false;
      }
    }
    void refresh();
    const timer = active ? window.setInterval(() => void refresh(), 2500) : undefined;
    return () => { controller.abort(); window.clearInterval(timer); };
  }, [workspaceId, runId, active]);

  if (failed) return <p role="alert">{copy.logFailed}</p>;
  if (content === undefined) return <p role="status">{copy.logLoading}</p>;
  return <pre className="auto-test-log" tabIndex={0}>{content}</pre>;
}
