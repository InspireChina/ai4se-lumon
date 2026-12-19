import {
  ArrowLeft, ArrowUpRight, Check, ChevronDown, ChevronRight, Clock3,
  History, ListFilter, LoaderCircle, Play, RotateCw, Square, CircleAlert,
  RotateCcw, Search,
} from "lucide-react";
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { ApiError, dashboardApi } from "../../app/api";
import { DashboardIcon, IconTile } from "../../shared/DashboardIcon";
import { useI18n } from "../../shared/i18n";
import { describeSchedule } from "../../shared/schedule";
import type { AutoTestHistory, AutoTestRun, AutoTestSettings } from "../../shared/types";
import { WorkflowStage, type StageState } from "../../shared/WorkflowStage";
import { messages, type Copy } from "./autoTestLabels";
import { caseStates, caseTotals, stages } from "./reportStatus";
import { AutoTestReport } from "./AutoTestReport";
import "./autoTest.css";
import "./autoTestReport.css";

type Props = {
  workspaceId: string;
  onSettings: () => void;
  onError: (error: string | null) => void;
};

const runStatuses = ["running", "awaitingReply", "attention", "blocked", "completed", "stopped", "interrupted"] as const;

function issueRowId(run: AutoTestRun): string {
  return `auto-test-open-${run.jira_site.toLowerCase()}-${run.issue_key}`;
}

function runDuration(run: AutoTestRun, now: number): string {
  const end = run.status === "running" ? now : Date.parse(run.finished_at ?? "");
  const seconds = Math.max(0, Math.floor((end - Date.parse(run.started_at)) / 1000));
  if (!Number.isFinite(seconds)) return "—";
  return seconds < 60 ? `${seconds}s` : `${Math.floor(seconds / 60)}m ${seconds % 60}s`;
}

function runLabel(run: AutoTestRun): (typeof runStatuses)[number] {
  if (run.pending_questions?.length) return "awaitingReply";
  const { failed, review, blocked, not_run } = run.counts;
  if (run.status === "completed" && (failed || review || blocked || not_run)) return "attention";
  return run.status;
}

function RunStatus({ run, copy }: { run: AutoTestRun; copy: Copy }): React.JSX.Element {
  const label = runLabel(run);
  const style = label === "blocked" || label === "attention" || label === "awaitingReply" ? "warning"
    : run.status === "completed" ? "ready" : run.status === "running" ? "running" : "neutral";
  return <span className={`status-pill status-${style}`}>
    <span className={`auto-test-dot is-${label === "awaitingReply" ? "blocked" : run.status}`} aria-hidden="true" />
    {run.status === "running" && run.stopping ? copy.stopping : copy[label]}
  </span>;
}

export function AutoTestPage({ workspaceId, onSettings, onError }: Props): React.JSX.Element {
  const { locale, t } = useI18n();
  const copy = messages[locale];
  const [history, setHistory] = useState<AutoTestHistory>();
  const [selection, setSelection] = useState<{ issue: AutoTestRun; run: AutoTestRun }>();
  const returnTo = useRef<{ origin: string; row: string; scrollY: number } | undefined>(undefined);
  const [settings, setSettings] = useState<AutoTestSettings>();
  const [pending, setPending] = useState(false);
  const [resetKey, setResetKey] = useState("");
  const [query, setQuery] = useState("");
  const [statusFilter, setStatusFilter] = useState("");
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

  const jiraConfigured = Boolean(settings?.jira_site && settings.jira_project);
  const missingEnvironment = settings?.platforms?.every(profile => !profile.environments.length);
  const setupHint = !jiraConfigured ? copy.connectJira
    : !settings?.trigger_jql.trim() ? copy.configure
    : missingEnvironment ? copy.chooseEnvironment : "";
  const configured = settings && !setupHint;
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
    : "";
  const date = new Intl.DateTimeFormat(locale, { dateStyle: "medium", timeStyle: "short" });

  useLayoutEffect(() => {
    if (issueRunId) {
      if (window.scrollY) window.scrollTo(0, 0);
      document.getElementById("auto-test-run-title")?.focus({ preventScroll: true });
    } else if (returnTo.current) {
      const { origin, row, scrollY } = returnTo.current;
      returnTo.current = undefined;
      if (window.scrollY !== scrollY) window.scrollTo(0, scrollY);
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
    returnTo.current = { origin, row: issueRowId(run), scrollY: window.scrollY };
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
      returnTo.current = { origin: "auto-test-runs-title", row: "auto-test-filter", scrollY: 0 };
      setStatusFilter("");
      setQuery("");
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

  const search = query.trim().toLowerCase();
  const visibleRuns = runs.filter(run =>
    (!statusFilter || runLabel(run) === statusFilter)
    && (!search || (run.issue_key + " " + run.issue_title).toLowerCase().includes(search))
  );
  const idle = !busy && configured && status?.status === "idle";
  const emptyHeading = runs.length ? copy.noMatch : idle ? copy.idle : copy.noRuns;
  const needsSetup = settings && !busy && !configured;
  return (
    <div className="page-stack auto-test">
      <div className="page-heading auto-test-heading">
        <div>
          <h1>{t("app.autoTest")}</h1>
          {schedule && <div className="auto-test-schedule">
            <Clock3 size={14} aria-hidden="true" />
            <span>{schedule}</span>
          </div>}
        </div>
        <div className="auto-test-toolbar">
          <button className={needsSetup ? "button button-primary" : "button button-secondary"} type="button" onClick={onSettings}>
            <DashboardIcon name="settings" size={15} />{copy.settings}
          </button>
          {!active && !needsSetup && <button className="button button-primary" type="button" disabled={pending || busy || !configured || !history}
            onClick={() => void perform(() => dashboardApi.startAutoTest(workspaceId))}>
            {checking ? <LoaderCircle size={15} className="spin" aria-hidden="true" /> : <Play size={15} aria-hidden="true" />}
            {checking ? copy.waiting : copy.run}
          </button>}
        </div>
      </div>
      {!busy && settings && (needsSetup || status?.status === "failed") &&
        <div className="auto-test-warning" role="status">
          <CircleAlert size={17} aria-hidden="true" />
          <span>{setupHint || copy.checkFailed}</span>
        </div>}
      {idle && runs.length > 0 && <p className="auto-test-idle" role="status">{copy.idle}</p>}
      {resetKey && !busy && !runs.some(run => run.issue_key === resetKey && run.jira_site === settings?.jira_site) &&
        <p className="auto-test-reset-done" role="status"><Check size={15} aria-hidden="true" />{copy.resetDone.replace("{key}", resetKey)}</p>}
      <RunProgress run={active ?? runs[0]} pending={pending} copy={copy} date={date} now={now}
        onOpen={(run) => openIssue(run, "auto-test-progress-open")} onStop={stop} />
      <section className="panel auto-test-runs" aria-labelledby="auto-test-runs-title">
        <div className="panel-heading">
          <div className="auto-test-list-heading">
            <h2 id="auto-test-runs-title" tabIndex={-1}>{copy.runs}</h2>
            {runs.length > 0 && <span className="auto-test-count">{visibleRuns.length}</span>}
          </div>
          {runs.length > 0 && <div className="auto-test-list-controls">
            <label className="auto-test-search">
              <Search size={15} aria-hidden="true" />
              <input type="search" aria-label={copy.search} placeholder={copy.search}
                value={query} onChange={event => setQuery(event.target.value)} />
            </label>
            <label className="auto-test-filter">
              <ListFilter size={14} aria-hidden="true" />
              <select id="auto-test-filter" value={statusFilter} aria-label={copy.status}
                onChange={event => setStatusFilter(event.target.value)}>
                <option value="">{copy.all}</option>
                {runStatuses.map(status => <option key={status} value={status}>{copy[status]}</option>)}
              </select>
              <ChevronDown size={13} aria-hidden="true" />
            </label>
          </div>}
        </div>
        {visibleRuns.length ? (
          <RunTable runs={visibleRuns} allRuns={runs} copy={copy} date={date} now={now} onOpen={openIssue} />
        ) : (
          <div className="auto-test-empty" role="status">
            <IconTile name="auto-test" className="auto-test-empty-icon" />
            <h3>{history ? emptyHeading : copy.loading}</h3>
            {runs.length > 0 && <button className="button button-secondary" type="button" onClick={() => {
              setQuery("");
              setStatusFilter("");
              document.getElementById("auto-test-filter")?.focus();
            }}>{copy.clear}</button>}
            {history && !runs.length && configured && !idle && !busy && <p>{copy.next}</p>}
          </div>
        )}
      </section>
    </div>
  );
}

function stageState(run: AutoTestRun | undefined, index: number, current: number): StageState {
  if (!run) return "pending";
  if (run.status === "completed") {
    if (stages[index] !== "testing") return "complete";
    if (run.counts.failed) return "failed";
    if (run.pending_questions?.length || run.counts.blocked || run.counts.not_run) return "blocked";
    return "complete";
  }
  // Some terminal receipts only say "finished". Do not guess where the run stopped.
  if (index < current) return "complete";
  if (index !== current) return "pending";
  if (run.status === "blocked") return "blocked";
  if (run.status !== "running") return "stopped";
  return run.stopping ? "pending" : "running";
}

function RunProgress({ run, pending, copy, date, now, onOpen, onStop }: {
  run: AutoTestRun | undefined; pending: boolean; copy: Copy;
  date: Intl.DateTimeFormat; now: number; onOpen: (run: AutoTestRun) => void; onStop: (run: AutoTestRun) => void;
}): React.JSX.Element {
  const stageIndex = stages.findIndex(stage => stage === run?.phase);
  const live = run?.status === "running";
  const title = live ? copy.running : run ? copy.latest : copy.workflow;
  return <section className="panel delivery-progress-panel auto-test-progress" aria-labelledby="auto-test-progress-title">
    <div className="panel-heading">
      <h2 id="auto-test-progress-title">{title}</h2>
      {live ? <button className="button button-secondary" type="button" disabled={pending || run.stopping} onClick={() => onStop(run)}>
        {run.stopping ? <LoaderCircle size={14} className="spin" aria-hidden="true" /> : <Square size={14} aria-hidden="true" />}
        {run.stopping ? copy.stopping : copy.stop}
      </button> : run && <RunStatus run={run} copy={copy} />}
    </div>
    <div className="delivery-progress-body">
      {run && <div className="delivery-facts auto-test-progress-facts">
        <div><span>{copy.issue}</span>
          <button id="auto-test-progress-open" className="auto-test-progress-open" type="button" onClick={() => onOpen(run)}>
            <span className="auto-test-issue-key">{run.issue_key}</span> <strong>{run.issue_title}</strong> <ChevronRight size={14} aria-hidden="true" />
          </button>
        </div>
        <div><span>{copy.started}</span><time dateTime={run.started_at}>{date.format(new Date(run.started_at))}</time></div>
        <div><span>{live ? copy.elapsed : copy.duration}</span><strong>{runDuration(run, now)}</strong></div>
      </div>}
      <ol className="delivery-stages auto-test-stages" aria-label={copy.progress}>
        {stages.map((stage, index) => (
          <WorkflowStage key={stage} label={copy[stage]} current={live && index === stageIndex}
            state={stageState(run, index, stageIndex)} />
        ))}
      </ol>
    </div>
  </section>;
}

function RunResults({ run, copy }: { run: AutoTestRun; copy: Copy }): React.JSX.Element {
  const totals = caseTotals(run);
  const results = caseStates.filter(name => totals[name]);
  return results.length ? <ul className="auto-test-result-summary">
    {results.map(name => <li key={name} className={`is-${name}`}><strong>{totals[name]}</strong> {copy[name]}</li>)}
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
            <td><RunStatus run={run} copy={copy} /></td>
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
  const showHistory = run.status !== "running" || attempts.length > 1 || run.attempt_count > 1;
  const historyRows = !attempts.length && run.attempt_count === 1 ? [run] : attempts;
  const issue = `https://${run.jira_site}/browse/${run.issue_key}`;

  return (
    <article className="auto-test-detail" aria-labelledby={caseId ? "auto-test-case-title" : "auto-test-run-title"}
      onKeyDown={event => {
        if (event.key !== "Escape" || caseId || pending || event.defaultPrevented) return;
        if (event.target instanceof Element && event.target.closest("dialog")) return;
        if (historyOpen) {
          setHistoryOpen(false);
          historyButton.current?.focus();
        } else onBack();
      }}>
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
          {showHistory && <button type="button" id="auto-test-attempts-title" ref={historyButton}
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
            {run.status === "blocked" && !run.pending_questions?.length && <button type="button" className="button button-secondary" onClick={onSettings}>
              <DashboardIcon name="settings" size={15} />{copy.settings}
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
        {showHistory && historyOpen && <section id="auto-test-attempts" aria-labelledby="auto-test-attempts-title">
          {historyRows.length > 0 ? (
            <div className="auto-test-attempt-scroll">
              <table className="auto-test-history auto-test-attempt-table" aria-labelledby="auto-test-attempts-title">
                <thead><tr><th scope="col">{copy.started}</th><th scope="col">{copy.status}</th>
                  <th scope="col" className="auto-test-table-results">{copy.results}</th><th scope="col">{copy.duration}</th></tr></thead>
                <tbody>{historyRows.map((attempt) => <tr key={attempt.run_id} className={attempt.run_id === run.run_id ? "is-selected" : undefined}>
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
          ) : <p className="auto-test-progress-empty" role="status">{copy.loading}</p>}
          {run.status !== "running" && <div className="auto-test-archive">
            <span>{copy.archive}</span>
            <button type="button" className="button button-secondary" disabled={pending || busy || !onReset} onClick={onReset}>
              <RotateCcw size={14} aria-hidden="true" />{copy.reset}
            </button>
          </div>}
        </section>}
      </div>
      <AutoTestReport key={run.run_id} run={run} workspaceId={workspaceId} copy={copy}
        caseId={caseId} onSelectCase={setCaseId} date={date} duration={runDuration(run, now)}
        pending={pending} busy={busy} perform={perform} />
    </article>
  );
}
