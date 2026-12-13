import {
  ArrowLeft, ArrowUpRight, Check, ChevronDown, ChevronRight, Clock3,
  Hash, History, ListFilter, LoaderCircle, Play, RotateCw, Square, Stethoscope,
  RotateCcw, X,
} from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, dashboardApi } from "../../app/api";
import { DashboardIcon, IconTile } from "../../shared/DashboardIcon";
import { useI18n } from "../../shared/i18n";
import { describeSchedule } from "../../shared/schedule";
import type { AutoTestHistory, AutoTestPreflight, AutoTestRun, AutoTestSettings } from "../../shared/types";
import { messages, outcomes, type Copy } from "./autoTestLabels";
import { AutoTestWorkflowDialog } from "./AutoTestWorkflowDialog";
import { AutoTestReport } from "./AutoTestReport";
import "./autoTest.css";
import "./autoTestReport.css";

type Props = {
  workspaceId: string;
  onSettings: () => void;
  onError: (error: string | null) => void;
};

const runStatuses = ["running", "completed", "blocked", "stopped", "interrupted"] as const;
const stages = ["preflight", "claiming", "planning", "preparing", "building", "testing"] as const;

function issueRowId(run: AutoTestRun): string {
  return `auto-test-open-${run.jira_site.toLowerCase()}-${run.issue_key}`;
}

function runDuration(run: AutoTestRun, now: number): string {
  const end = run.status === "running" ? now : Date.parse(run.finished_at ?? "");
  const seconds = Math.max(0, Math.floor((end - Date.parse(run.started_at)) / 1000));
  if (!Number.isFinite(seconds)) return "—";
  return seconds < 60 ? `${seconds}s` : `${Math.floor(seconds / 60)}m ${seconds % 60}s`;
}

function RunStatus({ run, copy }: { run: AutoTestRun; copy: Copy }): React.JSX.Element {
  const style = run.status === "completed" ? "ready"
    : run.status === "blocked" ? "warning" : run.status === "running" ? "running" : "neutral";
  return <span className={`status-pill status-${style}`}>
    <span className={`auto-test-dot is-${run.status}`} aria-hidden="true" />
    {run.status === "running" && run.stopping ? copy.stopping : copy[run.status]}
  </span>;
}

function phaseLabel(run: AutoTestRun, copy: Copy): string {
  if (run.status !== "running") return "";
  const phase = stages.find((stage) => stage === run.phase);
  return phase ? copy[phase] : "";
}

export function AutoTestPage({ workspaceId, onSettings, onError }: Props): React.JSX.Element {
  const { locale, t } = useI18n();
  const copy = messages[locale];
  const [history, setHistory] = useState<AutoTestHistory>();
  const [selection, setSelection] = useState<{ issue: AutoTestRun; run: AutoTestRun }>();
  const [workflowOpen, setWorkflowOpen] = useState(false);
  const returnTo = useRef<{ origin: string; row: string } | undefined>(undefined);
  const [settings, setSettings] = useState<AutoTestSettings>();
  const [pending, setPending] = useState(false);
  const [pilotIssue, setPilotIssue] = useState("");
  const [resetKey, setResetKey] = useState("");
  const [statusFilter, setStatusFilter] = useState("");
  const preflightButton = useRef<HTMLButtonElement>(null);
  const [preflight, setPreflight] = useState<AutoTestPreflight>();
  const [preflightPending, setPreflightPending] = useState(false);
  const [now, setNow] = useState(Date.now);
  const issueRunId = selection?.issue.run_id;
  const reportError = useCallback((error: unknown) => {
    onError(error instanceof ApiError ? error.message : t("app.dashboardRequestFailed"));
  }, [onError, t]);

  useEffect(() => {
    let current = true;
    void dashboardApi.autoTestSettings(workspaceId).then((settings) => {
      if (current) setSettings(settings);
    }).catch((error: unknown) => { if (current) reportError(error); });
    return () => { current = false; };
  }, [workspaceId, reportError]);

  useEffect(() => {
    let current = true;
    let refreshing = false;
    async function refresh(): Promise<void> {
      if (refreshing) return;
      refreshing = true;
      try {
        const next = await dashboardApi.autoTestHistory(workspaceId, issueRunId);
        if (current) setHistory(next);
      } catch (error: unknown) {
        if (current) reportError(error);
      } finally {
        refreshing = false;
      }
    }
    void refresh();
    const timer = window.setInterval(() => void refresh(), 2500);
    return () => { current = false; window.clearInterval(timer); };
  }, [workspaceId, issueRunId, reportError]);

  async function perform(request: () => Promise<unknown>): Promise<boolean> {
    setPending(true);
    onError(null);
    try {
      await request();
      setHistory(await dashboardApi.autoTestHistory(workspaceId, issueRunId));
      return true;
    } catch (error: unknown) {
      reportError(error);
      return false;
    } finally {
      setPending(false);
    }
  }

  async function checkEnvironment(): Promise<void> {
    setPreflight(undefined);
    setPreflightPending(true);
    onError(null);
    try {
      setPreflight(await dashboardApi.autoTestPreflight(workspaceId));
    } catch (error: unknown) {
      reportError(error);
    } finally {
      setPreflightPending(false);
    }
  }

  const jiraConfigured = Boolean(settings?.jira_site && settings.jira_project);
  const configured = settings && jiraConfigured && Boolean(settings.trigger_jql);
  const pilotKey = pilotIssue.trim().toUpperCase();
  const validPilot = /^[A-Z][A-Z0-9_]*-[1-9][0-9]*$/.test(pilotKey)
    && pilotKey.split("-")[0] === settings?.jira_project;
  const runs = history?.runs ?? [];
  const active = history?.active_run ?? undefined;
  const hasRunning = Boolean(active);
  const attempts = selection ? (history?.attempts ?? []).filter((run) => issueRowId(run) === issueRowId(selection.issue)) : [];
  const selected = selection && (
    (active?.run_id === selection.run.run_id ? active : undefined)
    ?? runs.find((run) => run.run_id === selection.run.run_id)
    ?? attempts.find((run) => run.run_id === selection.run.run_id)
    ?? selection.run
  );
  const busy = Boolean(history?.starting || hasRunning);
  const status = history?.poll;
  const checking = Boolean(history?.starting && !hasRunning);
  const schedule = settings?.enabled
    ? describeSchedule(settings.schedule_expression, t) ?? (settings.schedule_expression || t("settings.enabled"))
    : copy.scheduleOff;
  const idleMessage = status?.status === "idle" ? copy.idle : copy.noActive;
  const date = new Intl.DateTimeFormat(locale, { dateStyle: "medium", timeStyle: "short" });

  useEffect(() => {
    if (issueRunId) {
      document.getElementById("auto-test-run-title")?.focus();
    } else if (returnTo.current) {
      const { origin, row } = returnTo.current;
      (document.getElementById(origin) ?? document.getElementById(row) ?? document.getElementById("auto-test-filter"))?.focus();
    }
  }, [issueRunId]);

  useEffect(() => {
    if (!hasRunning) return;
    setNow(Date.now());
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [hasRunning]);

  function openIssue(run: AutoTestRun, origin = issueRowId(run)): void {
    returnTo.current = { origin, row: issueRowId(run) };
    setSelection({ issue: run, run });
  }

  function stop(run: AutoTestRun): void {
    void perform(() => dashboardApi.stopAutoTest(workspaceId, run.run_id));
  }

  async function resetCard(run: AutoTestRun): Promise<void> {
    if (pending || busy || !window.confirm(copy.confirmReset.replace("{key}", run.issue_key))) return;
    const ids = attempts.length ? attempts.map(item => item.run_id) : [run.run_id];
    setPending(true);
    onError(null);
    try {
      await dashboardApi.resetAutoTestCard(workspaceId, run.run_id, ids);
      returnTo.current = { origin: "auto-test-pilot-key", row: "auto-test-filter" };
      setStatusFilter("");
      setPilotIssue(run.issue_key);
      setResetKey(run.issue_key);
      setHistory(undefined);
      setSelection(undefined);
    } catch (error: unknown) {
      reportError(error);
    } finally {
      setPending(false);
    }
  }

  if (selected) {
    const canReset = settings?.jira_site === selected.jira_site && settings.jira_project === selected.issue_key.split("-")[0]
      && (attempts.length > 0 || selection?.issue.attempt_count === 1);
    return <div className="auto-test">
      <IssueDetail run={selected} attempts={attempts} workspaceId={workspaceId} copy={copy} date={date} now={now}
        pending={pending} busy={busy} perform={perform} onSettings={onSettings} onBack={() => setSelection(undefined)} onStop={() => stop(selected)}
        onReset={canReset ? () => void resetCard(selected) : undefined}
        onSelect={(run) => setSelection((current) => current && { ...current, run })}
        onRetest={async () => {
          if (await perform(() => dashboardApi.startAutoTest(workspaceId, selected.run_id))) {
            setSelection((current) => current?.run.run_id === selected.run_id ? undefined : current);
          }
        }} />
    </div>;
  }

  const visibleRuns = statusFilter ? runs.filter(run => run.status === statusFilter) : runs;
  const emptyHeading = runs.length ? copy.noMatch : copy.noRuns;
  const canPilot = validPilot && jiraConfigured && history && !pending && !busy;
  return (
    <div className="page-stack auto-test">
      <div className="page-heading auto-test-heading">
        <div>
          <h1>{t("app.autoTest")}</h1>
          {settings && <div className="auto-test-schedule">
            <Clock3 size={14} aria-hidden="true" />
            <span>{schedule}</span>
            {history && !active && (checking || !status?.detail) && <span role="status">{checking ? copy.waiting : idleMessage}</span>}
          </div>}
        </div>
        <div className="auto-test-toolbar">
          <button className="button button-secondary" type="button" onClick={onSettings}>
            <DashboardIcon name="settings" size={15} />{copy.settings}
          </button>
          <button className="button button-secondary" type="button" onClick={() => setWorkflowOpen(true)}>
            <DashboardIcon name="flows" size={15} />{copy.workflow}
          </button>
          <button ref={preflightButton} className="button button-secondary" type="button" disabled={preflightPending}
            aria-busy={preflightPending} aria-label={preflightPending ? copy.checkingEnvironment : undefined}
            onClick={() => void checkEnvironment()}>
            {preflightPending ? <LoaderCircle size={15} className="spin" aria-hidden="true" />
              : <Stethoscope size={15} aria-hidden="true" />}
            {copy.checkEnvironment}
          </button>
          <button className="button button-primary" type="button" disabled={pending || busy || !configured || !history}
            onClick={() => void perform(() => dashboardApi.startAutoTest(workspaceId))}>
            {checking ? <LoaderCircle size={15} className="spin" aria-hidden="true" /> : <Play size={15} aria-hidden="true" />}
            {copy.run}
          </button>
        </div>
      </div>
      {!busy && status?.detail && <p className="auto-test-poll" role="status">{status.detail}</p>}
      {resetKey && !busy && !runs.some(run => run.issue_key === resetKey && run.jira_site === settings?.jira_site) &&
        <p className="auto-test-reset-done" role="status"><Check size={15} aria-hidden="true" />{copy.resetDone.replace("{key}", resetKey)}</p>}
      {preflight && <section className="panel auto-test-diagnostics" aria-label={copy.checkEnvironment} aria-live="polite">
        <div className="panel-heading">
          <h2>{copy.checkEnvironment}</h2>
          <button type="button" className="auto-test-file-action" aria-label={t("app.close")} onClick={() => {
            setPreflight(undefined);
            preflightButton.current?.focus();
          }}><X size={17} aria-hidden="true" /></button>
        </div>
        <ul className="auto-test-checks">
          {preflight.checks.map(check => <li key={check.name}>
            <strong>{check.name}</strong>
            <span className={`status-pill status-${check.status === "ready" ? "ready" : check.status === "blocked" ? "warning" : "neutral"}`}>
              {copy[check.status]}
            </span>
            <p>{check.detail}</p>
          </li>)}
          {Object.entries(preflight.qa_variables).map(([name, present]) => <li key={name}>
            <code>{name}</code><span className={`status-pill ${present ? "status-ready" : "status-neutral"}`}>{present ? copy.ready : copy.missing}</span>
          </li>)}
        </ul>
      </section>}
      {active && <RunningProgress run={active} pending={pending} copy={copy} date={date} now={now}
        onOpen={(run) => openIssue(run, "auto-test-running-open")} onStop={stop} />}
      <section className="panel auto-test-runs" aria-labelledby="auto-test-runs-title">
        <div className="panel-heading">
          <div className="auto-test-list-heading">
            <h2 id="auto-test-runs-title">{copy.runs}</h2>
            {runs.length > 0 && <label className="auto-test-filter">
              <ListFilter size={14} aria-hidden="true" />
              <select id="auto-test-filter" value={statusFilter} aria-label={copy.status}
                onChange={event => setStatusFilter(event.target.value)}>
                <option value="">{copy.all}</option>
                {runStatuses.map(status => <option key={status} value={status}>{copy[status]}</option>)}
              </select>
              <ChevronDown size={13} aria-hidden="true" />
            </label>}
          </div>
          <form className="auto-test-pilot" onSubmit={(event) => {
            event.preventDefault();
            if (!canPilot) return;
            setResetKey("");
            void perform(() => dashboardApi.startAutoTest(workspaceId, undefined, pilotKey));
          }}>
            <label>
              <Hash size={14} aria-hidden="true" />
              <input id="auto-test-pilot-key" className="text-input" value={pilotIssue} maxLength={80} aria-label={copy.pilotIssue}
                placeholder={settings?.jira_project ? `${settings.jira_project}-123` : "QA-123"}
                spellCheck={false} autoComplete="off" onChange={(event) => { setResetKey(""); setPilotIssue(event.target.value); }} />
            </label>
            <button type="submit" className="button button-secondary"
              disabled={!canPilot}>{copy.pilot}</button>
          </form>
        </div>
        {visibleRuns.length ? (
          <RunTable runs={visibleRuns} allRuns={runs} copy={copy} date={date} now={now} onOpen={openIssue} />
        ) : (
          <div className="auto-test-empty" role="status">
            <IconTile name="auto-test" className="auto-test-empty-icon" />
            <h3>{history ? emptyHeading : copy.loading}</h3>
            {history && !runs.length && <p>{configured === false ? copy.configure : copy.next}</p>}
          </div>
        )}
      </section>
      {workflowOpen && <AutoTestWorkflowDialog workspaceId={workspaceId} onClose={() => setWorkflowOpen(false)} />}
    </div>
  );
}

function RunningProgress({ run, pending, copy, date, now, onOpen, onStop }: {
  run: AutoTestRun; pending: boolean; copy: Copy;
  date: Intl.DateTimeFormat; now: number; onOpen: (run: AutoTestRun) => void; onStop: (run: AutoTestRun) => void;
}): React.JSX.Element {
  const stageIndex = stages.findIndex((stage) => stage === run.phase);
  return <section className="panel delivery-progress-panel auto-test-running" aria-labelledby="auto-test-running-title">
    <div className="panel-heading">
      <h2 id="auto-test-running-title">{copy.running}</h2>
      <button className="button button-secondary" type="button" disabled={pending || run.stopping} onClick={() => onStop(run)}>
        {run.stopping ? <LoaderCircle size={14} className="spin" aria-hidden="true" /> : <Square size={14} aria-hidden="true" />}
        {run.stopping ? copy.stopping : copy.stop}
      </button>
    </div>
    <div className="delivery-progress-body">
      <div className="delivery-facts auto-test-running-facts">
        <div><span>{copy.issue}</span>
          <button id="auto-test-running-open" className="auto-test-running-open" type="button" onClick={() => onOpen(run)}>
            <span className="auto-test-issue-key">{run.issue_key}</span> <strong>{run.issue_title}</strong>
          </button>
        </div>
        <div><span>{copy.started}</span><time dateTime={run.started_at}>{date.format(new Date(run.started_at))}</time></div>
        <div><span>{copy.elapsed}</span><strong>{runDuration(run, now)}</strong></div>
      </div>
      <ol className="delivery-stages auto-test-stages" aria-label={copy.progress}>
        {stages.map((stage, index) => {
          const current = index === stageIndex;
          const complete = index < stageIndex;
          return <li key={stage} className={complete ? "is-complete" : current ? `is-active${run.stopping ? "" : " is-running"}` : undefined}
            aria-current={current ? "step" : undefined}>
            <span className="delivery-stage-marker" aria-hidden="true">
              {complete ? <Check size={13} /> : current && !run.stopping ? <LoaderCircle size={13} className="spin" /> : <span className="auto-test-stage-dot" />}
            </span>
            <span>{copy[stage]}</span>
          </li>;
        })}
      </ol>
    </div>
  </section>;
}

function RunResults({ run, copy }: { run: AutoTestRun; copy: Copy }): React.JSX.Element {
  const results = outcomes.filter((name) => run.counts[name]);
  return results.length ? <ul className="auto-test-result-summary">
    {results.map((name) => <li key={name} className={`is-${name}`}><strong>{run.counts[name]}</strong> {copy[name]}</li>)}
  </ul> : <span>—</span>;
}

function RunTable({ runs, allRuns, copy, date, now, onOpen }: {
  runs: AutoTestRun[]; allRuns: AutoTestRun[]; now: number; copy: Copy; date: Intl.DateTimeFormat; onOpen: (run: AutoTestRun) => void;
}): React.JSX.Element {
  return (
    <table className="auto-test-history" aria-label={copy.runs}>
      <thead>
        <tr>
          <th scope="col">{copy.issue}</th>
          <th scope="col">{copy.status}</th>
          <th scope="col" className="auto-test-table-results">{copy.results}</th>
          <th scope="col" className="auto-test-table-date">{copy.latest}</th>
          <th scope="col" className="auto-test-table-duration">{copy.duration}</th>
        </tr>
      </thead>
      <tbody>
        {runs.map((run) => {
          const phase = phaseLabel(run, copy);
          const showSite = allRuns.some((other) => other !== run && other.issue_key === run.issue_key);
          return <tr key={issueRowId(run)}>
            <th scope="row">
              <button id={issueRowId(run)} type="button" className="auto-test-open" onClick={() => onOpen(run)}>
                <span className="auto-test-open-name">
                  <span className="auto-test-issue-meta">
                    <span className="auto-test-issue-key">{run.issue_key}</span>
                    {showSite && <span>{run.jira_site}</span>}
                    {run.attempt_count > 1 && <span>{copy.runCount.replace("{count}", String(run.attempt_count))}</span>}
                  </span>
                  <strong>{run.issue_title}</strong>
                </span>
              </button>
            </th>
            <td>
              <RunStatus run={run} copy={copy} />
              {phase && <span className="auto-test-table-phase">{phase}</span>}
            </td>
            <td className="auto-test-table-results"><RunResults run={run} copy={copy} /></td>
            <td className="auto-test-table-date">
              <time dateTime={run.started_at}>{date.format(new Date(run.started_at))}</time>
            </td>
            <td className="auto-test-table-duration">
              <span>{runDuration(run, now)}<ChevronRight size={16} aria-hidden="true" /></span>
            </td>
          </tr>;
        })}
      </tbody>
    </table>
  );
}

function IssueDetail({ run, attempts, workspaceId, copy, date, now, pending, busy, perform, onSettings, onBack, onSelect, onStop, onRetest, onReset }: {
  run: AutoTestRun; attempts: AutoTestRun[]; workspaceId: string; copy: Copy; pending: boolean; busy: boolean;
  date: Intl.DateTimeFormat; now: number; perform: (request: () => Promise<unknown>) => Promise<boolean>;
  onSettings: () => void; onBack: () => void; onSelect: (run: AutoTestRun) => void; onStop: () => void; onRetest: () => Promise<void>;
  onReset?: () => void;
}): React.JSX.Element {
  const [caseId, setCaseId] = useState<string>();
  const [historyOpen, setHistoryOpen] = useState(false);
  const historyButton = useRef<HTMLButtonElement>(null);
  const hasAttempts = attempts.length > 1 || run.attempt_count > 1;
  const issue = `https://${run.jira_site}/browse/${run.issue_key}`;
  const phase = phaseLabel(run, copy);

  return (
    <article className="auto-test-detail" aria-labelledby={caseId ? "auto-test-case-title" : "auto-test-run-title"}>
      <div hidden={Boolean(caseId)}>
        <div className="auto-test-detail-meta">
          <button className="auto-test-back" type="button" disabled={pending} onClick={onBack}>
            <ArrowLeft size={15} aria-hidden="true" />{copy.runs}
          </button>
          <ChevronRight size={14} aria-hidden="true" />
          <a className="auto-test-issue-link auto-test-issue-key" href={issue} target="_blank" rel="noreferrer">
            {run.issue_key}<ArrowUpRight size={13} aria-hidden="true" />
          </a>
          <RunStatus run={run} copy={copy} />
          {phase && <span role="status">{phase}</span>}
          {hasAttempts && <button type="button" id="auto-test-attempts-title" ref={historyButton}
            className="auto-test-disclosure" aria-expanded={historyOpen} aria-controls="auto-test-attempts"
            onClick={() => setHistoryOpen(open => !open)}>
            <History size={15} aria-hidden="true" />{copy.attempts}
            <span className="auto-test-count">{attempts.length || run.attempt_count}</span>
            <ChevronDown size={14} aria-hidden="true" />
          </button>}
        </div>
        <header className="page-heading auto-test-detail-header">
          <h1 id="auto-test-run-title" tabIndex={-1} className={/^[【「『（]/.test(run.issue_title) ? "has-opening-bracket" : undefined}>
            {run.issue_title}
          </h1>
          <div className="auto-test-toolbar">
            {run.status === "blocked" && <button type="button" className="button button-secondary" onClick={onSettings}>
              <DashboardIcon name="settings" size={15} />{copy.settings}
            </button>}
            {run.status !== "running" && <button type="button" className="button button-secondary"
              disabled={pending || busy || !onReset} onClick={onReset}>
              <RotateCcw size={14} aria-hidden="true" />{copy.reset}
            </button>}
            {run.status === "running" ? (
              <button className="button button-secondary" type="button" disabled={pending || run.stopping} onClick={onStop}>
                <Square size={14} aria-hidden="true" />{run.stopping ? copy.stopping : copy.stop}
              </button>
            ) : (
              <button className="button button-primary" type="button" disabled={pending || busy} onClick={() => void onRetest()}>
                <RotateCw size={14} aria-hidden="true" />{copy.retry}
              </button>
            )}
          </div>
        </header>
        {hasAttempts && <section id="auto-test-attempts" hidden={!historyOpen} aria-labelledby="auto-test-attempts-title">
          {attempts.length > 0 ? (
            <div className="auto-test-attempt-scroll">
              <table className="auto-test-history auto-test-attempt-table" aria-labelledby="auto-test-attempts-title">
                <thead><tr><th scope="col">{copy.started}</th><th scope="col">{copy.status}</th>
                  <th scope="col" className="auto-test-table-results">{copy.results}</th><th scope="col">{copy.duration}</th></tr></thead>
                <tbody>{attempts.map((attempt) => <tr key={attempt.run_id} className={attempt.run_id === run.run_id ? "is-selected" : undefined}>
                  <th scope="row"><button className="auto-test-attempt-open" type="button"
                    aria-current={attempt.run_id === run.run_id ? "true" : undefined} onClick={() => {
                      onSelect(attempt);
                      setHistoryOpen(false);
                      historyButton.current?.focus();
                    }}>
                    <time dateTime={attempt.started_at}>{date.format(new Date(attempt.started_at))}</time>
                  </button></th>
                  <td><RunStatus run={attempt} copy={copy} /></td>
                  <td className="auto-test-table-results"><RunResults run={attempt} copy={copy} /></td>
                  <td className="auto-test-attempt-duration">{runDuration(attempt, now)}</td>
                </tr>)}</tbody>
              </table>
            </div>
          ) : <p className="auto-test-running-empty" role="status">{copy.loading}</p>}
        </section>}
      </div>
      <AutoTestReport key={run.run_id} run={run} workspaceId={workspaceId} copy={copy}
        caseId={caseId} onSelectCase={setCaseId} date={date} duration={runDuration(run, now)}
        pending={pending} busy={busy} perform={perform} />
    </article>
  );
}
