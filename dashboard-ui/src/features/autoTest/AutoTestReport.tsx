import {
  ChevronDown, ChevronRight, CircleAlert, CircleX, Download,
  FileSpreadsheet, Image, ListFilter, LoaderCircle, Terminal, Video,
} from "lucide-react";
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { dashboardApi } from "../../app/api";
import { DashboardIcon } from "../../shared/DashboardIcon";
import { useI18n } from "../../shared/i18n";
import type { AutoTestCaseDetail, AutoTestRun, AutoTestRunDetail } from "../../shared/types";
import { testTargetLabel } from "../settings/platformLabels";
import { AutoTestCasePage, CaseStatus, caseTargets } from "./AutoTestCasePage";
import type { Copy } from "./autoTestLabels";
import { caseState, caseStates, caseTitle, caseTotals, pathLabel, phaseLabel, type CaseState } from "./reportStatus";
import { TestNotes } from "./TestNotes";
import { EvidencePreview, type EvidenceFile } from "./EvidencePreview";

export function AutoTestReport({ run, workspaceId, copy, date, duration, pending, busy, perform, caseId, onSelectCase }: {
  run: AutoTestRun; workspaceId: string; copy: Copy; pending: boolean; busy: boolean;
  caseId?: string; onSelectCase: (id?: string) => void;
  date: Intl.DateTimeFormat; duration: string;
  perform: (request: () => Promise<unknown>) => Promise<boolean>;
}): React.JSX.Element {
  const [filter, setFilter] = useState("");
  const [section, setSection] = useState<Section>();
  const returnTo = useRef<{ origin: string; scrollY: number } | null>(null);
  const [preview, setPreview] = useState<EvidenceFile>();
  const [detail, setDetail] = useState<AutoTestRunDetail>();
  const [detailError, setDetailError] = useState<string>();
  const counts = JSON.stringify(run.counts);
  useEffect(() => {
    const controller = new AbortController();
    void dashboardApi.autoTestRun(workspaceId, run.run_id, controller.signal).then((value) => {
      if (!controller.signal.aborted) { setDetail(value); setDetailError(undefined); }
    }).catch((error: unknown) => {
      if (!controller.signal.aborted) setDetailError(error instanceof Error ? error.message : copy.previewFailed);
    });
    return () => controller.abort();
  }, [workspaceId, run.run_id, run.status, run.phase, run.detail, run.jira.status, run.artifacts.length, run.current_case_id, run.current_step, run.has_log, counts, copy.previewFailed]);
  const fileBase = `/api/workspaces/${workspaceId}/auto-test/runs/${run.run_id}/artifacts/`;

  const cases = detail?.cases ?? [];
  const targets = new Set(cases.flatMap(caseTargets));
  const totals = caseTotals(run, cases);
  const statuses = caseStates.filter(state => totals[state]);
  const activeFilter = statuses.find(status => status === filter);
  const visibleCases = cases.filter(item => !activeFilter || caseState(run, item) === activeFilter);
  const selected = cases.find(item => item.case_id === caseId);
  const evidencePreview = preview && <EvidencePreview file={preview} copy={copy} onClose={() => setPreview(undefined)} />;

  useLayoutEffect(() => {
    if (caseId) {
      if (!selected) onSelectCase();
      return;
    }
    const target = returnTo.current;
    if (!target) return;
    returnTo.current = null;
    if (window.scrollY !== target.scrollY) window.scrollTo(0, target.scrollY);
    const row = document.getElementById(target.origin);
    (row ?? document.getElementById("auto-test-run-title"))?.focus();
  }, [caseId, selected, onSelectCase]);

  function openCase(id: string, origin: string): void {
    returnTo.current = { origin, scrollY: window.scrollY };
    onSelectCase(id);
  }

  if (detail && selected) {
    const files = [
      ...selected.artifacts,
      ...run.artifacts.filter(file => file.kind === "workbook" && !file.case_id),
    ];
    // A live result can change status while the user is reading it.
    const siblings = visibleCases.includes(selected) ? visibleCases : cases;
    return <>
      <AutoTestCasePage item={selected} cases={siblings} detail={detail} run={run} copy={copy} onSelectCase={onSelectCase}
        evidence={<EvidenceFiles files={files} copy={copy} fileBase={fileBase} onPreview={setPreview} />}>
        {detailError && <p role="alert">{detailError}</p>}
        <RunFeedback key={selected.case_id} run={run} workspaceId={workspaceId} copy={copy} item={selected} />
      </AutoTestCasePage>
      {evidencePreview}
    </>;
  }

  return <div className="auto-test-report">
    <div className="auto-test-report-main">
      <RunFeedback run={run} workspaceId={workspaceId} copy={copy}
        currentCase={cases.find(item => item.case_id === run.current_case_id)} onSelectCase={openCase} />
      {!!detail?.blocked_origins?.length && <section className="auto-test-diagnostics">
        <h2>{copy.blockedOrigins}</h2><ul>{detail.blocked_origins.map(origin => <li key={origin}>{origin}</li>)}</ul>
      </section>}
      {detailError && <p role="alert">{detailError}</p>}
      {!detail && !detailError && <p role="status" className="auto-test-notes">{copy.loading}</p>}
      {detail && <ReportPanels detail={detail} run={run} copy={copy} cases={visibleCases} statuses={statuses}
        selected={section} setSelected={setSection}
        filter={activeFilter ?? ""} onFilter={setFilter} onSelectCase={openCase} />}
    </div>
    <aside className="auto-test-report-side" aria-labelledby="auto-test-summary-title">
      <section className="auto-test-summary">
        <h2 id="auto-test-summary-title">{copy.summary}</h2>
        <OutcomeSummary copy={copy} totals={totals} statuses={statuses} />
        <dl className="auto-test-run-timing">
          <div><dt>{copy.started}</dt>
            <dd><time dateTime={run.started_at}>{date.format(new Date(run.started_at))}</time></dd>
          </div>
          {run.finished_at && <div><dt>{copy.finished}</dt>
            <dd><time dateTime={run.finished_at}>{date.format(new Date(run.finished_at))}</time></dd>
          </div>}
          {(run.finished_at || run.status === "running") && <div><dt>{copy.duration}</dt><dd>{duration}</dd></div>}
          {targets.size > 0 && <div><dt>{copy.platform}</dt><dd>{Array.from(targets).join(", ")}</dd></div>}
        </dl>
      </section>
      <EvidenceFiles files={run.artifacts} copy={copy} fileBase={fileBase} onPreview={setPreview} />
      {run.publishable && (
        <section className="auto-test-publication" aria-label={copy.publication}>
          <div>
            <div className="auto-test-publication-status">
              <h2>{copy.publication}</h2>
              <span className={`status-pill status-${run.jira.status === "published" ? "ready" : run.jira.status === "failed" ? "warning" : "neutral"}`}>{copy[run.jira.status]}</span>
            </div>
            {run.jira.detail && <p className="auto-test-notes">{run.jira.detail}</p>}
          </div>
          {run.jira.status !== "published" && (
            <button className="button button-secondary" type="button" disabled={pending || busy}
              onClick={() => void perform(() => dashboardApi.publishAutoTest(workspaceId, run.run_id))}>
              {copy.publish}
            </button>
          )}
        </section>
      )}
      {detail && (detail.model_name || detail.revisions.length > 0 || Object.keys(detail.builds).length > 0) &&
        <details className="auto-test-provenance">
          <summary>{copy.provenance}<ChevronDown size={16} aria-hidden="true" /></summary>
          {detail.model_name && <p>{copy.model} · {detail.model_name}</p>}
          {detail.revisions.map(revision => <p key={revision.repository}>
            <DashboardIcon name="branch" size={13} />{revision.repository}@{revision.branch} ({revision.sha.slice(0, 8)})
          </p>)}
          {Object.entries(detail.builds).map(([platform, build]) => <p key={platform}>{platform} · {build}</p>)}
        </details>}
    </aside>
    {evidencePreview}
  </div>;
}

function EvidenceFiles({ files, copy, fileBase, onPreview }: {
  files: AutoTestRun["artifacts"]; copy: Copy; fileBase: string; onPreview: (file: EvidenceFile) => void;
}): React.JSX.Element | null {
  const { locale } = useI18n();
  if (!files.length) return null;
  return <section className="auto-test-evidence" aria-labelledby="auto-test-evidence-title">
    <h2 id="auto-test-evidence-title">{copy.files}</h2>
    <ul>
      {files.map((file) => {
        const Icon = file.kind === "workbook" ? FileSpreadsheet : file.kind === "screenshot" ? Image : Video;
        const typeLabel = file.kind === "screenshot" ? copy.screenshot : copy.recording;
        const label = file.kind === "workbook" ? copy.workbook
          : [typeLabel, file.case_id, testTargetLabel(file.platform, file.target, locale), file.attempt && file.attempt > 1 ? `#${file.attempt}` : ""].filter(Boolean).join(" · ");
        const url = fileBase + encodeURIComponent(file.filename);
        return (
          <li key={file.filename}>
            <button className="auto-test-file-preview" type="button" title={file.filename} aria-haspopup="dialog"
              onClick={() => onPreview({ kind: file.kind, url, label })}>
              <Icon size={17} className={`auto-test-file-icon is-${file.kind}`} aria-hidden="true" />
              <strong className="auto-test-file-name">{label}</strong>
            </button>
            <a className="auto-test-file-action" href={url} download
              aria-label={`${copy.download} ${label}`} title={copy.download}>
              <Download size={15} aria-hidden="true" />
            </a>
          </li>
        );
      })}
    </ul>
  </section>;
}

type OpenCase = (id: string, origin: string) => void;

function RunFeedback({ run, item, currentCase, onSelectCase, workspaceId, copy }: {
  run: AutoTestRun; item?: AutoTestCaseDetail; currentCase?: AutoTestCaseDetail; onSelectCase?: OpenCase;
  workspaceId: string; copy: Copy;
}): React.JSX.Element | null {
  const current = run.status === "running" && (!item || run.current_case_id === item.case_id);
  const showStep = current && run.phase === "testing" && !!run.current_step && !!run.total_steps;
  // A run can contain several different blockers. Only show the selected case's own finding.
  const message = item?.detail === "Awaiting execution." ? "" : (item ?? run).detail;
  const status = item?.status ?? run.status;
  const showLog = run.has_log && (!item || current || status === "blocked" || status === "failed");
  if (!message && !current && !showLog) return null;

  const phase = run.stopping ? copy.stopping : phaseLabel(run, copy) || copy.running;
  return <div className={`auto-test-feedback is-${current ? "running" : status}`}>
    {(message || current) && <div className="auto-test-message">
      {current && <LoaderCircle className={run.stopping ? "" : "spin"} size={18} aria-hidden="true" />}
      {status === "blocked" && <CircleAlert size={18} aria-hidden="true" />}
      {status === "failed" && <CircleX size={18} aria-hidden="true" />}
      <div>
        {current && <div role="status" className="auto-test-now">
          <strong>{phase}</strong>
          {run.current_case_id && !item && !currentCase && <span>{run.current_case_id}</span>}
          {showStep && <span>{copy.step} {run.current_step}/{run.total_steps}</span>}
        </div>}
        {current && currentCase && onSelectCase && <button type="button" className="auto-test-current-case"
          id="auto-test-current-case" onClick={event => onSelectCase(currentCase.case_id, event.currentTarget.id)}>
          <span>{currentCase.case_id}</span>{caseTitle(currentCase)}<ChevronRight size={15} aria-hidden="true" />
        </button>}
        {message && <RunMessage message={message} blocked={status === "blocked"}
          mockReview={item?.simulated && status === "review"} copy={copy} />}
      </div>
    </div>}
    {showLog && <RunLog workspaceId={workspaceId} runId={run.run_id} active={run.status === "running"} copy={copy} />}
  </div>;
}

function RunMessage({ message, blocked, mockReview, copy }: {
  message: string; blocked: boolean; mockReview?: boolean; copy: Copy;
}): React.JSX.Element {
  const dataBlocked = blocked && /^(?:TC-\d+:\s*)?Test data unavailable(?: for |\.|$)/.test(message);
  if (dataBlocked || mockReview) {
    return <>
      <strong>{mockReview ? copy.mockScope : copy.dataBlocked}</strong>
      {dataBlocked && <p>{copy.dataAction}</p>}
      <details>
        <summary>{copy.diagnostic}<ChevronDown size={14} aria-hidden="true" /></summary>
        <pre>{message}</pre>
      </details>
    </>;
  }
  const [headline, ...lines] = message.trim().split("\n");
  if (!lines.length && headline.length <= 180) return <span>{headline}</span>;
  return <details>
    <summary><span>{headline}</span><ChevronDown size={15} aria-hidden="true" /></summary>
    {lines.length > 0 && <pre>{lines.join("\n")}</pre>}
  </details>;
}

function OutcomeSummary({ totals, statuses, copy }: {
  totals: Partial<Record<CaseState, number>>; statuses: CaseState[]; copy: Copy;
}): React.JSX.Element | null {
  if (!statuses.length) return null;
  const total = statuses.reduce((sum, state) => sum + (totals[state] ?? 0), 0);
  return <div className="auto-test-outcomes">
    <div className="auto-test-case-total">{copy.total}<strong>{total}</strong></div>
    {statuses.length > 1 && <div className="auto-test-distribution" aria-hidden="true">
      {statuses.map(name => <span key={name} className={`is-${name}`} style={{ flex: totals[name] }} />)}
    </div>}
    <dl>
      {statuses.map(name => (
        <div key={name} className={`is-${name}`}><dt>{copy[name]}</dt><dd>{totals[name]}</dd></div>
      ))}
    </dl>
  </div>;
}

const sections = ["cases", "criteria", "gaps"] as const;
type Section = (typeof sections)[number];

function ReportPanels({ detail, run, copy, cases, statuses, filter, onFilter, onSelectCase, selected, setSelected }: {
  detail: AutoTestRunDetail; run: AutoTestRun; copy: Copy; cases: AutoTestCaseDetail[]; statuses: CaseState[];
  filter: string; onFilter: (status: string) => void; onSelectCase: OpenCase;
  selected?: Section; setSelected: (section: Section) => void;
}): React.JSX.Element | null {
  const tabs = useRef<HTMLDivElement>(null);
  const available = sections.filter(name => detail[name].length > 0);
  if (!available.length) return null;
  const current = selected && available.includes(selected) ? selected : available[0];
  const tabbed = available.length > 1;

  function navigate(event: React.KeyboardEvent<HTMLButtonElement>, index: number): void {
    const last = available.length - 1;
    let next: number;
    switch (event.key) {
      case "ArrowRight": next = index === last ? 0 : index + 1; break;
      case "ArrowLeft": next = index === 0 ? last : index - 1; break;
      case "Home": next = 0; break;
      case "End": next = last; break;
      default: return;
    }
    event.preventDefault();
    setSelected(available[next]);
    tabs.current?.querySelectorAll("button")[next]?.focus();
  }

  return <section className="auto-test-panels" aria-label={copy.results}>
    <div className="auto-test-panel-header">
      {tabbed ? <div className="auto-test-tabs" role="tablist" aria-label={copy.results} ref={tabs}>
        {available.map((name, index) => (
          <button key={name} type="button" id={`auto-test-tab-${name}`} role="tab"
            aria-controls={`auto-test-panel-${name}`} aria-selected={name === current} tabIndex={name === current ? 0 : -1}
            onClick={() => setSelected(name)} onKeyDown={event => navigate(event, index)}>
            {copy[name]}<span className="auto-test-count">{detail[name].length}</span>
          </button>
        ))}
      </div> : <h2>{copy[current]}<span className="auto-test-count">{detail[current].length}</span></h2>}
      {current === "cases" && statuses.length > 1 && <label className="auto-test-filter">
        <ListFilter size={14} aria-hidden="true" />
        <select aria-label={copy.caseStatus} value={filter} onChange={event => onFilter(event.target.value)}>
          <option value="">{copy.all}</option>
          {statuses.map(name => <option key={name} value={name}>{copy[name]}</option>)}
        </select>
        <ChevronDown size={13} aria-hidden="true" />
      </label>}
    </div>
    {available.map(name => <div key={name} id={`auto-test-panel-${name}`} hidden={name !== current}
      role={tabbed ? "tabpanel" : undefined} aria-labelledby={tabbed ? `auto-test-tab-${name}` : undefined}
      tabIndex={tabbed && name !== "cases" ? 0 : undefined}>
      {name === "cases" && <div className="auto-test-cases">
        {cases.map(item => (
          <button type="button" className="auto-test-case" id={`auto-test-open-case-${item.case_id}`}
            key={item.case_id} onClick={event => onSelectCase(item.case_id, event.currentTarget.id)}>
            <span className="auto-test-case-title">
              <strong>{caseTitle(item)}</strong>
              <span className="auto-test-case-meta">
                {[item.case_id, pathLabel(item.path, copy), ...item.ac_refs].filter(Boolean).map((label, index) =>
                  <span key={index}>{label}</span>)}
              </span>
            </span>
            <CaseStatus run={run} item={item} copy={copy} />
            <ChevronRight size={16} aria-hidden="true" />
          </button>
        ))}
      </div>}
      {name === "criteria" && <dl className="auto-test-criteria">
        {detail.criteria.map((criterion, index) => {
          const linked = detail.cases.filter(item => item.ac_refs.includes(criterion.id));
          return <div key={criterion.id}>
            <dt>{criterion.id}</dt>
            <dd>
              <strong>{criterion.quote}</strong>
              {criterion.gap && <p><span>{copy.needsCheck}</span> {criterion.gap}</p>}
              {linked.length ? <div className="auto-test-linked-cases">
                {linked.map(item => <button key={item.case_id} type="button" title={caseTitle(item)}
                  id={`auto-test-criterion-${index}-${item.case_id}`}
                  onClick={event => onSelectCase(item.case_id, event.currentTarget.id)}>
                  {item.case_id}<CaseStatus run={run} item={item} copy={copy} />
                  <ChevronRight size={14} aria-hidden="true" />
                </button>)}
              </div> : <p>{copy.noLinkedCases}</p>}
            </dd>
          </div>;
        })}
      </dl>}
      {name === "gaps" && <TestNotes detail={detail} copy={copy} />}
    </div>)}
  </section>;
}

function RunLog({ workspaceId, runId, active, copy }: {
  workspaceId: string; runId: string; active: boolean; copy: Copy;
}): React.JSX.Element {
  const [open, setOpen] = useState(false);
  const [content, setContent] = useState<string>();
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    if (!open) return;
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
  }, [workspaceId, runId, active, open]);

  return <>
    <button type="button" className="auto-test-disclosure" aria-expanded={open} aria-controls="auto-test-run-log"
      onClick={() => setOpen(value => !value)}>
      <Terminal size={15} aria-hidden="true" />{copy.log}<ChevronDown size={14} aria-hidden="true" />
    </button>
    <div id="auto-test-run-log" hidden={!open}>
      {failed ? <p role="alert">{copy.logFailed}</p>
        : content === undefined ? <p role="status">{copy.logLoading}</p>
        : <pre className="auto-test-log" tabIndex={0}>{content}</pre>}
    </div>
  </>;
}
