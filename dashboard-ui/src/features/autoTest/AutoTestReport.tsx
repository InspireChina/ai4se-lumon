import {
  ChevronDown, ChevronRight, CircleAlert, CircleCheck, ClipboardList, Download, Eye,
  Clock3, FileJson, FileSpreadsheet, Image, LoaderCircle, Maximize2, Video, Workflow, X,
} from "lucide-react";
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { dashboardApi } from "../../app/api";
import { DashboardIcon } from "../../shared/DashboardIcon";
import { RunStages, runDuration } from "./RunStages";
import { Diagnostics } from "./Diagnostics";
import type { AutoTestCaseDetail, AutoTestRun, AutoTestRunDetail } from "../../shared/types";
import { platformNames } from "../settings/platformLabels";
import { AutoTestCasePage, CaseStatus, ManualCasePage, caseIcons, caseTargets, type ManualEntry } from "./AutoTestCasePage";
import type { Copy } from "./autoTestLabels";
import { activeSteps, caseState, caseStates, caseTitle, caseTotals, pathLabel, phaseLabel, type CaseState } from "./reportStatus";
import { TestNotes } from "./TestNotes";
import { EvidencePreview, type EvidenceFile } from "./EvidencePreview";

export function AutoTestReport({ run, workspaceId, copy, date, now, outcomeSlot, pending, busy, perform, caseId, onSelectCase }: {
  run: AutoTestRun; workspaceId: string; copy: Copy; pending: boolean; busy: boolean;
  caseId?: string; onSelectCase: (id?: string) => void;
  date: Intl.DateTimeFormat; now: number; outcomeSlot?: HTMLDivElement | null;
  perform: (request: () => Promise<unknown>) => Promise<boolean>;
}): React.JSX.Element {
  const [expanded, setExpanded] = useState(false);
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
  }, [workspaceId, run.run_id, run.status, run.phase, run.detail, run.jira.status, run.artifacts.length, run.current_case_id, run.current_step, run.has_log, counts, run.manual_count, copy.previewFailed]);
  const fileBase = `/api/workspaces/${workspaceId}/auto-test/runs/${run.run_id}/artifacts/`;

  const allCases = detail?.cases ?? [];
  const cases = allCases.filter(item => !item.superseded_by);
  const manual: ManualEntry[] = (detail?.manual_checks ?? []).map((check, i) => ({
    check, ac_refs: check.ac_refs,
    case_id: "case_id" in check ? check.case_id : `MT-${String(i + 1).padStart(3, "0")}`,
    title: "title" in check ? check.title : check.action,
  }));
  const selectedManual = manual.find(item => item.case_id === caseId);
  const manualActive = section === "manual_checks" || (!section && !allCases.length && !!manual.length);
  const previous = allCases.filter(item => item.superseded_by);
  const targets = new Set(cases.flatMap(caseTargets));
  const totals = caseTotals(run, cases);
  const activeFilter = caseStates.find(status => status === filter && totals[status]);
  const visibleCases = cases.filter(item => !activeFilter || caseState(run, item) === activeFilter);
  const selected = allCases.find(item => item.case_id === caseId);
  const evidencePreview = preview && <EvidencePreview file={preview} copy={copy} onClose={() => setPreview(undefined)} />;

  useLayoutEffect(() => {
    if (caseId) {
      if (detail && !selected && !selectedManual) onSelectCase();
      return;
    }
    const target = returnTo.current;
    if (!target) return;
    returnTo.current = null;
    if (window.scrollY !== target.scrollY) window.scrollTo(0, target.scrollY);
    const row = document.getElementById(target.origin);
    (row ?? document.getElementById("auto-test-run-title"))?.focus();
  }, [caseId, detail, selected, selectedManual, onSelectCase]);

  function openCase(id: string, origin: string): void {
    returnTo.current = { origin, scrollY: window.scrollY };
    onSelectCase(id);
  }

  const navigation = selected && !visibleCases.includes(selected) ? cases : visibleCases;
  const siblings = selected?.superseded_by ? previous : navigation;
  const outcomes = <OutcomeFilters copy={copy} totals={totals} filter={activeFilter}
    manualCount={run.manual_count ?? manual.length} manualActive={manualActive}
    onManual={() => { setFilter(""); setSection("manual_checks"); }}
    onFilter={status => { setFilter(status); setSection("cases"); }} />;
  const diagnostics = (item?: AutoTestCaseDetail) => <Diagnostics key={item?.case_id ?? run.run_id}
    run={run} detail={detail} workspaceId={workspaceId} item={item} copy={copy} error={detailError} />;
  const media = (item: AutoTestCaseDetail) => caseMedia(item, copy, fileBase, setPreview);

  const workbook = run.artifacts.find(file => file.kind === "workbook");
  const workbookUrl = workbook && fileBase + encodeURIComponent(workbook.filename);
  const attention = priorities.map(status => cases.find(item => item.status === status)).find(Boolean);
  const focus = run.status === "running" ? cases.find(item => item.case_id === run.current_case_id) : attention;
  const gaps = !!detail?.gaps.length || detail?.criteria.some(ac => ac.gap);
  return <div className="auto-test-report">
    {outcomeSlot ? createPortal(outcomes, outcomeSlot) : outcomes}
    <section className="auto-test-summary" aria-label={copy.summary}>
      {!run.jira.manually_completed_at &&
        <RunConclusion run={run} copy={copy} cases={cases} focus={focus} gaps={gaps} onSelectCase={openCase} />}
      <div className="auto-test-metrics">
        <h2><Workflow size={16} aria-hidden="true" />Workflow</h2>
        <span className="auto-test-total"><Clock3 size={15} aria-hidden="true" />{copy.totalTime}
          <strong>{runDuration(run, now)}</strong>
        </span>
        <div className="auto-test-run-meta">
          <time dateTime={run.started_at}>{date.format(new Date(run.started_at))}</time>
          {cases.length > 0 && <span><DashboardIcon name={cases[0].primary_platform} size={15} />
            {Array.from(targets).join(", ")}</span>}
        </div>
        {diagnostics()}
        {workbookUrl && <div className="auto-test-media">
          <button type="button" className="auto-test-file-action" title={copy.workbook} aria-label={copy.workbook}
            aria-haspopup="dialog" onClick={() => setPreview({ kind: "workbook", url: workbookUrl, label: copy.workbook })}>
            <FileSpreadsheet size={17} aria-hidden="true" />
          </button>
          <a className="button button-secondary" href={workbookUrl} download>
            <Download size={15} aria-hidden="true" />{copy.downloadExcel}
          </a>
        </div>}
      </div>
      <RunStages run={run} copy={copy} now={now} />
    </section>
    {detailError && <p role="alert">{copy.detailFailed}</p>}
    {!detail && !detailError && <p role="status" className="auto-test-notes">{copy.loading}</p>}
    {detail && <ReportPanels detail={detail} run={run} copy={copy} cases={visibleCases} manual={manual}
      media={item => media(item)()} previous={previous} expanded={expanded} setExpanded={setExpanded}
      selected={section} setSelected={name => { if (name === "manual_checks") setFilter(""); setSection(name); }}
      filter={activeFilter ?? ""} currentCase={caseId} onSelectCase={openCase} />}
    {run.publishable && run.jira.status !== "published" && <div className="auto-test-publication">
      <span>{copy.publication} · {copy[run.jira.status]}</span>
      <button className="button button-secondary" type="button" disabled={pending || busy}
        onClick={() => void perform(() => dashboardApi.publishAutoTest(workspaceId, run.run_id))}>
        {copy.publish}
      </button>
    </div>}
    {detail && selected && <AutoTestCasePage item={selected} cases={siblings} detail={detail} run={run} copy={copy}
      date={date} onSelectCase={onSelectCase} evidence={media(selected)} diagnostics={diagnostics(selected)}>
      {(selected.superseded_by || selected.simulated || selected.status === "blocked" ||
        (run.status === "running" && selected.case_id === run.current_case_id)) &&
        <Conclusion run={run} copy={copy} item={selected} onSelectCase={id => onSelectCase(id)} />}
    </AutoTestCasePage>}
    {detail && selectedManual && <ManualCasePage item={selectedManual} cases={manual} detail={detail}
      copy={copy} onSelectCase={onSelectCase} />}
    {evidencePreview}
  </div>;
}

function caseMedia(item: AutoTestCaseDetail, copy: Copy, fileBase: string, onPreview: (file: EvidenceFile) => void) {
  const multipleTargets = caseTargets(item).length > 1;
  const files = item.artifacts.filter(file => file.kind !== "workbook" && file.case_id === item.case_id)
    .map(file => {
      const action = file.kind === "screenshot"
        ? copy.previewImage
        : file.kind === "record"
          ? copy.previewRecord
          : copy.previewVideo;
      const target = [file.platform && platformNames[file.platform], file.target].filter(Boolean).join(" · ");
      const diagnostic = file.purpose === "diagnostic" || ["blocked", "not_run"].includes(item.status);
      const context = [file.step && copy.step + " " + file.step, file.attempt && file.attempt > 1 && "#" + file.attempt,
        item.simulated && "Mock", diagnostic && copy.diagnosticOnly];
      const label = [action, item.case_id, item.title, target, ...context].filter(Boolean).join(" · ");
      const source = file.step ? item.steps[file.step - 1] : undefined;
      const assigned = source && source.platform === file.platform && (source.target ?? null) === (file.target ?? null)
        ? file.step : 0;
      const caption = file.kind === "record" && file.summary
        ? file.summary
        : [action, (multipleTargets || !assigned) && target, ...context].filter(Boolean).join(" · ");
      return { kind: file.kind, label, caption, diagnostic, assigned, url: fileBase + encodeURIComponent(file.filename) };
    });
  const images = files.filter(file => file.kind === "screenshot").sort((a, b) =>
    (a.assigned || Infinity) - (b.assigned || Infinity));
  // The list has one shortcut to the gallery. Keep unassigned files outside numbered steps.
  return function renderMedia(step?: number): React.JSX.Element | null {
    const visible = files.filter(file => step === undefined
      ? file.kind === "video" || file.kind === "record" || file === images[0] : file.assigned === step);
    if (!visible.length) return null;
    return <div className="auto-test-media">
      {visible.map(file => {
        const screenshot = file.kind === "screenshot";
        const thumbnail = step !== undefined && screenshot;
        const Icon = screenshot ? Image : file.kind === "record" ? FileJson : Video;
        return <button key={file.url} type="button"
          className={thumbnail ? "auto-test-thumbnail" : "auto-test-file-action auto-test-file-preview"}
          aria-label={file.label} title={file.label} aria-haspopup="dialog"
          onClick={() => onPreview({ ...file, images: screenshot ? images : undefined })}>
          {thumbnail ? <>
            <img loading="lazy" src={file.url + "?inline=true"} alt={file.label} />
            <Maximize2 size={16} aria-hidden="true" />
          </> : <Icon size={17} aria-hidden="true" />}
          {step !== undefined && (!thumbnail || !step || file.diagnostic || item.simulated) && <span>{file.caption}</span>}
          {step === undefined && file.diagnostic && <CircleAlert className="auto-test-diagnostic-mark" size={13} aria-hidden="true" />}
        </button>;
      })}
    </div>;
  };
}

type OpenCase = (id: string, origin: string) => void;

const priorities = ["blocked", "failed", "review", "not_run"] as const;

function blocker(detail: string, copy: Copy): { reason: string; action?: string } {
  const scope = detail.match(/(?:version probe|QA deployment) for ([\w.-]+)(?: in (development|test|staging|uat)\b)?/i);
  const suffix = scope ? " · " + scope.slice(1).filter(Boolean).join(" · ") : "";
  if (/does not match the pinned revision/i.test(detail)) {
    return { reason: copy.deploymentMismatch + suffix, action: copy.revisionHint };
  }
  if (/version probe|unable to verify the QA deployment/i.test(detail)) {
    return { reason: copy.deploymentMissing + suffix, action: copy.deploymentHint };
  }
  if (/mock login blocked/i.test(detail)) return { reason: copy.mockLogin, action: copy.mockLoginHint };
  if (/did not request the prepared mock API/i.test(detail)) return { reason: copy.mockMissing, action: copy.mockHint };
  if (/test data unavailable|no eligible|prerequisite/i.test(detail)) return { reason: copy.dataBlocked, action: copy.dataHint };
  if (/account|login|sign.in|permission/i.test(detail)) return { reason: copy.accountBlocked };
  if (/timed? ?out|time limit/i.test(detail)) return { reason: copy.timeoutBlocked };
  if (/build|startup|launch/i.test(detail)) return { reason: copy.buildBlocked };
  return { reason: copy.setupBlocked };
}

type ConclusionProps = {
  run: AutoTestRun; item?: AutoTestCaseDetail; focus?: AutoTestCaseDetail; gaps?: boolean;
  copy: Copy; onSelectCase: OpenCase;
};

function RunConclusion({ cases, ...props }: ConclusionProps & { cases: AutoTestCaseDetail[] }): React.JSX.Element | null {
  const { run, copy, onSelectCase } = props;
  if (run.status !== "completed" && run.status !== "blocked") return <Conclusion {...props} />;
  const groups = new Map<string, { action?: string; ids: string[] }>();
  for (const item of cases) {
    if (item.status !== "blocked") continue;
    const { reason, action } = blocker(item.detail || run.detail, copy);
    const group = groups.get(reason) ?? { action, ids: [] };
    group.ids.push(item.case_id);
    groups.set(reason, group);
  }
  const questionId = run.jira.question_comment_id ?? (run.jira.publication_version === 2 ? null : run.jira.comment_id);
  const questions = questionId ? run.pending_questions : undefined;
  if (!groups.size && !questions?.length) {
    if (run.status === "completed" && !run.counts.blocked && !run.counts.not_run) {
      return props.gaps ? <Conclusion run={run} copy={copy} gaps onSelectCase={onSelectCase} /> : null;
    }
    return <Conclusion {...props} />;
  }
  return <div className="auto-test-blockers">
    {Array.from(groups, ([reason, { action, ids }]) =>
      <div key={reason} className="auto-test-feedback is-blocked">
        <div className="auto-test-message">
          <CircleAlert size={17} aria-hidden="true" />
          <div><strong>{reason}</strong>{action && <p>{action}</p>}</div>
        </div>
        <div className="auto-test-blocked-cases">
          {ids.map(id => <button type="button" key={id} id={"auto-test-blocked-" + id}
            aria-label={copy.viewCase + " · " + id} onClick={event => onSelectCase(id, event.currentTarget.id)}>
            {id}<ChevronRight size={13} aria-hidden="true" />
          </button>)}
        </div>
      </div>)}
    {!!questions?.length && questionId && <div className="auto-test-feedback auto-test-reply is-blocked">
      <strong>{copy.answerHint}</strong>
      <ol className="auto-test-questions">
        {questions.map((question, index) => <li key={index}>{question}</li>)}
      </ol>
      <a className="button button-secondary" target="_blank" rel="noreferrer"
        href={`https://${run.jira_site}/browse/${run.issue_key}?focusedCommentId=${encodeURIComponent(questionId)}`}>
        {copy.replyInJira}
      </a>
    </div>}
  </div>;
}

function Conclusion({ run, item, focus, gaps, copy, onSelectCase }: ConclusionProps): React.JSX.Element {
  const current = run.status === "running" && (!item || run.current_case_id === item.case_id);
  const target = item ?? focus;
  const steps = activeSteps(run, target);
  const range = steps && (steps.first === steps.last ? steps.first : `${steps.first}–${steps.last}`);
  const link = item?.superseded_by ?? focus?.case_id;
  const outcome = focus?.status ?? (!gaps ? priorities.find(name => run.counts[name]) : undefined);
  const final = outcome ?? (gaps ? "review" : "completed");
  const status = run.status === "completed" ? final : run.status;
  const state = item ? caseState(run, item) : status;
  const Icon = current ? LoaderCircle : state === "review" ? Eye :
    item?.superseded_by || state === "passed" || state === "completed" ? CircleCheck : CircleAlert;
  const problem = state === "blocked" && !item?.superseded_by ? blocker(target?.detail || run.detail, copy) : undefined;
  function message(): string {
    if (item?.superseded_by) return copy.replaced;
    if (current) return run.stopping ? copy.stopping : phaseLabel(run, copy) || copy.running;
    if (problem) return problem.reason;
    if (target?.simulated) return copy.mockScope;
    if (state === "review") {
      if (target?.observations.some(entry => entry.platform === "capability" && !entry.matched)) return copy.checkBackend;
      if (target && /test data unavailable|unverified data/i.test(target.detail)) return copy.dataBlocked;
      return gaps && !target ? copy.incomplete : copy.reviewAction;
    }
    if (state === "failed") return copy.failedAction;
    if (state === "passed") return copy.confirmed;
    if (state === "completed") return run.counts.passed ? copy.allPassed : copy.completed;
    return copy[state];
  }
  return <div className={`auto-test-feedback is-${current ? "running" : item?.superseded_by ? "passed" : state}`}>
    <div className="auto-test-message" role="status">
      <Icon className={current && !run.stopping ? "spin" : ""} size={17} aria-hidden="true" />
      <div><strong className={current ? "auto-test-now" : undefined}>
        {message()}{steps ? " · " + copy.step + " " + range + "/" + run.total_steps : ""}
      </strong>{problem?.action && <p>{problem.action}</p>}</div>
    </div>
    {link && <button type="button" className="auto-test-current-case" id={item ? "auto-test-replacement-case" : "auto-test-current-case"}
      aria-label={[copy.viewCase, link, focus && caseTitle(focus)].filter(Boolean).join(" · ")}
      onClick={event => onSelectCase(link, event.currentTarget.id)}>
      {focus ? caseTitle(focus) : copy.viewCase + " · " + link}<ChevronRight size={15} aria-hidden="true" />
    </button>}
  </div>;
}

function OutcomeFilters({ totals, copy, filter, onFilter, manualCount, manualActive, onManual }: {
  totals: Partial<Record<CaseState, number>>; copy: Copy;
  manualCount: number; manualActive: boolean; onManual: () => void;
  filter?: string; onFilter: (status: string) => void;
}): React.JSX.Element | null {
  const hasAutomated = caseStates.some(state => totals[state]);
  if (!hasAutomated && !manualCount) return null;
  return <div className="auto-test-outcomes" role="group" aria-label={copy.caseStatus}>
    {hasAutomated && caseStates.map(state => {
      const count = totals[state] ?? 0;
      if (!count && !["passed", "failed", "review"].includes(state)) return null;
      const Icon = caseIcons[state];
      return <button key={state} type="button" className={`is-${state}`} disabled={!count}
        aria-pressed={filter === state} onClick={() => onFilter(filter === state ? "" : state)}>
        <Icon size={15} aria-hidden="true" /><strong>{count}</strong> {state === "review" && !manualCount ? copy.manualReview : copy[state]}
      </button>;
    })}
    {manualCount > 0 && <button type="button" className="is-manual" aria-pressed={manualActive} onClick={onManual}>
      <ClipboardList size={15} aria-hidden="true" /><strong>{manualCount}</strong> {copy.manual_checks}
    </button>}
    {filter && <button type="button" onClick={() => onFilter("")}>{copy.allCases}<X size={14} aria-hidden="true" /></button>}
  </div>;
}

const sections = ["cases", "manual_checks", "criteria", "gaps"] as const;
type Section = (typeof sections)[number];

function ReportPanels({ media, previous, expanded, setExpanded, detail, run, copy, cases, manual, currentCase, filter, onSelectCase, selected, setSelected }: {
  detail: AutoTestRunDetail; run: AutoTestRun; copy: Copy; cases: AutoTestCaseDetail[]; currentCase?: string;
  manual: ManualEntry[];
  filter: string; onSelectCase: OpenCase;
  media: (item: AutoTestCaseDetail) => React.JSX.Element | null;
  previous: AutoTestCaseDetail[]; expanded: boolean; setExpanded: (expanded: boolean) => void;
  selected?: Section; setSelected: (section: Section) => void;
}): React.JSX.Element | null {
  const tabs = useRef<HTMLDivElement>(null);
  const available = sections.filter(name => detail[name]?.length);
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

  function row(item: AutoTestCaseDetail | ManualEntry): React.JSX.Element {
    const subtitle = "check" in item ? item.ac_refs.join(", ") : pathLabel(item.path, copy);
    return <div key={item.case_id} className="auto-test-row">
      <button type="button" className="auto-test-case" aria-haspopup="dialog" aria-expanded={currentCase === item.case_id} id={`auto-test-open-case-${item.case_id}`}
        onClick={event => onSelectCase(item.case_id, event.currentTarget.id)}>
        <strong>{caseTitle(item)}</strong>
        <span className="auto-test-case-meta">{item.case_id} · {subtitle}</span>
        <span className="sr-only">{"check" in item ? copy.pendingManual : copy[caseState(run, item)]}</span>
      </button>
      {"check" in item ? <ManualStatus copy={copy} /> : <>{media(item)}<CaseStatus run={run} item={item} copy={copy} /></>}
      <ChevronRight size={16} aria-hidden="true" />
    </div>;
  }

  function count(name: Section): number {
    return name === "cases" ? cases.length : detail[name]?.length ?? 0;
  }

  return <section className="auto-test-panels" aria-label={copy.results}>
    <div className="auto-test-panel-header">
      {tabbed ? <div className="auto-test-tabs" role="tablist" aria-label={copy.results} ref={tabs}>
        {available.map((name, index) => (
          <button key={name} type="button" id={`auto-test-tab-${name}`} role="tab"
            aria-controls={`auto-test-panel-${name}`} aria-selected={name === current} tabIndex={name === current ? 0 : -1}
            onClick={() => setSelected(name)} onKeyDown={event => navigate(event, index)}>
            {name === "cases" && manual.length ? copy.automatedCases : copy[name]}<span className="auto-test-count">{count(name)}</span>
          </button>
        ))}
      </div> : <h2>{copy[current]}<span className="auto-test-count">{count(current)}</span></h2>}
    </div>
    {available.map(name => <div key={name} id={`auto-test-panel-${name}`} hidden={name !== current}
      role={tabbed ? "tabpanel" : undefined} aria-labelledby={tabbed ? `auto-test-tab-${name}` : undefined}
      tabIndex={tabbed && name !== "cases" && name !== "manual_checks" ? 0 : undefined}>
      {name === "manual_checks" && <div className="auto-test-cases">{manual.map(row)}</div>}
      {name === "cases" && <div className="auto-test-cases">
        {cases.map(row)}
        {!filter && previous.length > 0 && <div className="auto-test-superseded">
          <button type="button" className="auto-test-disclosure" aria-expanded={expanded}
            aria-controls="auto-test-previous" onClick={() => setExpanded(!expanded)}>
            {copy.superseded} ({previous.length})<ChevronDown size={14} aria-hidden="true" />
          </button>
          <div id="auto-test-previous" hidden={!expanded}>{expanded && previous.map(row)}</div>
        </div>}
      </div>}
      {name === "criteria" && <dl className="auto-test-criteria">
        {detail.criteria.map((criterion, index) => {
          const linked = [...detail.cases.filter(item => !item.superseded_by), ...manual]
            .filter(item => item.ac_refs.includes(criterion.id));
          return <div key={criterion.id}>
            <dt>{criterion.id}</dt>
            <dd>
              <strong>{criterion.quote}</strong>
              {criterion.gap && <p><span>{copy.needsCheck}</span> {criterion.gap}</p>}
              {linked.length ? <div className="auto-test-linked-cases">
                {linked.map(item => <button key={item.case_id} type="button" title={caseTitle(item)}
                  id={`auto-test-criterion-${index}-${item.case_id}`}
                  onClick={event => onSelectCase(item.case_id, event.currentTarget.id)}>
                  {item.case_id}{"check" in item ? <ManualStatus copy={copy} /> : <CaseStatus run={run} item={item} copy={copy} />}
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

function ManualStatus({ copy }: { copy: Copy }): React.JSX.Element {
  return <span className="auto-test-case-status is-manual"><ClipboardList size={15} aria-hidden="true" />{copy.pendingManual}</span>;
}
