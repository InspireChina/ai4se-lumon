import {
  ChevronDown, ChevronRight, CircleAlert, CircleCheck, Download, Eye,
  FileSpreadsheet, Image, ListFilter, LoaderCircle, Video,
} from "lucide-react";
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { dashboardApi } from "../../app/api";
import { Diagnostics } from "./Diagnostics";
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
  }, [workspaceId, run.run_id, run.status, run.phase, run.detail, run.jira.status, run.artifacts.length, run.current_case_id, run.current_step, run.has_log, counts, copy.previewFailed]);
  const fileBase = `/api/workspaces/${workspaceId}/auto-test/runs/${run.run_id}/artifacts/`;

  const allCases = detail?.cases ?? [];
  const cases = allCases.filter(item => !item.superseded_by);
  const previous = allCases.filter(item => item.superseded_by);
  const targets = new Set(cases.flatMap(caseTargets));
  const totals = caseTotals(run, cases);
  const statuses = caseStates.filter(state => totals[state]);
  const activeFilter = statuses.find(status => status === filter);
  const visibleCases = cases.filter(item => !activeFilter || caseState(run, item) === activeFilter);
  const selected = allCases.find(item => item.case_id === caseId);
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

  const media = (item: AutoTestCaseDetail) =>
    <CaseMedia item={item} fileBase={fileBase} copy={copy} onPreview={setPreview} />;
  const diagnostics = <Diagnostics key={selected?.case_id ?? run.run_id} run={run} detail={detail}
    workspaceId={workspaceId} item={selected} copy={copy} error={detailError} />;

  if (detail && selected) {
    const siblings = selected.superseded_by ? previous : visibleCases.includes(selected) ? visibleCases : cases;
    return <>
      <AutoTestCasePage item={selected} cases={siblings} detail={detail} run={run} copy={copy}
        onSelectCase={onSelectCase} evidence={media(selected)}>
        <Conclusion run={run} copy={copy} item={selected} onSelectCase={id => onSelectCase(id)} />
      </AutoTestCasePage>
      {diagnostics}
      {evidencePreview}
    </>;
  }

  const workbook = run.artifacts.find(file => file.kind === "workbook");
  const workbookUrl = workbook && fileBase + encodeURIComponent(workbook.filename);
  const attention = priorities.map(status => cases.find(item => item.status === status)).find(Boolean);
  const focus = run.status === "running" ? cases.find(item => item.case_id === run.current_case_id) : attention;
  const gaps = !!detail?.gaps.length || detail?.criteria.some(ac => ac.gap);
  return <div className="auto-test-report">
    <section className="auto-test-summary" aria-label={copy.summary}>
      <div className="auto-test-metrics">
        <OutcomeSummary copy={copy} totals={totals} statuses={statuses} />
        <div className="auto-test-timing">
          <span>{copy.duration}</span><strong>{duration}</strong>
        </div>
        <div className="auto-test-run-meta">
          <time dateTime={run.started_at}>{date.format(new Date(run.started_at))}</time>
          {targets.size > 0 && <span>{Array.from(targets).join(", ")}</span>}
        </div>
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
      <Conclusion run={run} copy={copy} focus={focus} gaps={gaps} onSelectCase={openCase} />
    </section>
    {detailError && <p role="alert">{copy.detailFailed}</p>}
    {!detail && !detailError && <p role="status" className="auto-test-notes">{copy.loading}</p>}
    {detail && <ReportPanels detail={detail} run={run} copy={copy} cases={visibleCases} statuses={statuses}
      media={media} previous={previous} expanded={expanded} setExpanded={setExpanded}
      selected={section} setSelected={setSection}
      filter={activeFilter ?? ""} onFilter={setFilter} onSelectCase={openCase} />}
    {run.publishable && run.jira.status !== "published" && <div className="auto-test-publication">
      <span>{copy.publication} · {copy[run.jira.status]}</span>
      <button className="button button-secondary" type="button" disabled={pending || busy}
        onClick={() => void perform(() => dashboardApi.publishAutoTest(workspaceId, run.run_id))}>
        {copy.publish}
      </button>
    </div>}
    {diagnostics}
    {evidencePreview}
  </div>;
}

function CaseMedia({ item, copy, fileBase, onPreview }: {
  item: AutoTestCaseDetail; copy: Copy; fileBase: string; onPreview: (file: EvidenceFile) => void;
}): React.JSX.Element | null {
  const { locale } = useI18n();
  const files = item.artifacts.filter(file => file.kind !== "workbook");
  if (!files.length) return null;
  return <div className="auto-test-media">
    {files.map(file => {
      const screenshot = file.kind === "screenshot";
      const Icon = screenshot ? Image : Video;
      const label = [screenshot ? copy.previewImage : copy.previewVideo, item.case_id,
        testTargetLabel(file.platform, file.target, locale), file.attempt && file.attempt > 1 ? "#" + file.attempt : ""]
        .filter(Boolean).join(" · ");
      return <button key={file.filename} type="button" className="auto-test-file-action auto-test-file-preview"
        aria-label={label} title={label} aria-haspopup="dialog"
        onClick={() => onPreview({ kind: file.kind, label, url: fileBase + encodeURIComponent(file.filename) })}>
        <Icon size={17} aria-hidden="true" />
      </button>;
    })}
  </div>;
}

type OpenCase = (id: string, origin: string) => void;

const priorities = ["blocked", "failed", "review", "not_run"] as const;

function blockedMessage(detail: string, copy: Copy): string {
  if (/test data unavailable|no eligible|prerequisite/i.test(detail)) return copy.dataBlocked;
  if (/account|login|sign.in|permission/i.test(detail)) return copy.accountBlocked;
  if (/timed? ?out|time limit/i.test(detail)) return copy.timeoutBlocked;
  if (/build|startup|launch/i.test(detail)) return copy.buildBlocked;
  return copy.setupBlocked;
}

function Conclusion({ run, item, focus, gaps, copy, onSelectCase }: {
  run: AutoTestRun; item?: AutoTestCaseDetail; focus?: AutoTestCaseDetail; gaps?: boolean;
  copy: Copy; onSelectCase: OpenCase;
}): React.JSX.Element {
  const current = run.status === "running" && (!item || run.current_case_id === item.case_id);
  const showStep = current && run.phase === "testing" && run.current_step && run.total_steps;
  const target = item ?? focus;
  const link = item?.superseded_by ?? focus?.case_id;
  const outcome = focus?.status ?? priorities.find(name => run.counts[name]);
  const final = outcome ?? (gaps ? "review" : "completed");
  const status = run.status === "completed" ? final : run.status;
  const state = item ? caseState(run, item) : status;
  const Icon = current ? LoaderCircle : state === "review" ? Eye :
    item?.superseded_by || state === "passed" || state === "completed" ? CircleCheck : CircleAlert;
  function message(): string {
    if (item?.superseded_by) return copy.replaced;
    if (current) return run.stopping ? copy.stopping : phaseLabel(run, copy) || copy.running;
    if (state === "blocked") return blockedMessage(target?.detail || run.detail, copy);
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
      <strong className={current ? "auto-test-now" : undefined}>
        {message()}{showStep ? " · " + copy.step + " " + run.current_step + "/" + run.total_steps : ""}
      </strong>
    </div>
    {link && <button type="button" className="auto-test-current-case" id="auto-test-current-case"
      aria-label={[copy.viewCase, link, focus && caseTitle(focus)].filter(Boolean).join(" · ")}
      onClick={event => onSelectCase(link, event.currentTarget.id)}>
      {focus ? caseTitle(focus) : copy.viewCase + " · " + link}<ChevronRight size={15} aria-hidden="true" />
    </button>}
  </div>;
}

function OutcomeSummary({ totals, statuses, copy }: {
  totals: Partial<Record<CaseState, number>>; statuses: CaseState[]; copy: Copy;
}): React.JSX.Element | null {
  if (!statuses.length) return null;
  const total = statuses.reduce((sum, state) => sum + (totals[state] ?? 0), 0);
  return <div className="auto-test-outcomes">
    <div className="auto-test-case-total">
      <svg viewBox="0 0 80 80" aria-hidden="true">
        {statuses.map((name, index) => {
          const length = 100 * (totals[name] ?? 0) / total;
          const offset = statuses.slice(0, index).reduce((sum, key) => sum + (totals[key] ?? 0), 0);
          return <circle key={name} className={`is-${name}`} cx="40" cy="40" r="35" pathLength="100"
            strokeDasharray={Math.max(0.5, length - (statuses.length > 1 ? 0.8 : 0)) + " 100"} strokeDashoffset={-100 * offset / total} />;
        })}
      </svg>
      <strong>{total}</strong><span>{copy.total}</span>
    </div>
    <dl>
      {statuses.map(name => (
        <div key={name} className={`is-${name}`}><dt>{copy[name]}</dt><dd>{totals[name]}</dd></div>
      ))}
    </dl>
  </div>;
}

const sections = ["cases", "criteria", "gaps"] as const;
type Section = (typeof sections)[number];

function ReportPanels({ media, previous, expanded, setExpanded, detail, run, copy, cases, statuses, filter, onFilter, onSelectCase, selected, setSelected }: {
  detail: AutoTestRunDetail; run: AutoTestRun; copy: Copy; cases: AutoTestCaseDetail[]; statuses: CaseState[];
  filter: string; onFilter: (status: string) => void; onSelectCase: OpenCase;
  media: (item: AutoTestCaseDetail) => React.JSX.Element;
  previous: AutoTestCaseDetail[]; expanded: boolean; setExpanded: (expanded: boolean) => void;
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

  function row(item: AutoTestCaseDetail): React.JSX.Element {
    return <div key={item.case_id} className="auto-test-row">
      <button type="button" className="auto-test-case" id={`auto-test-open-case-${item.case_id}`}
        onClick={event => onSelectCase(item.case_id, event.currentTarget.id)}>
        <strong>{caseTitle(item)}</strong>
        <span className="auto-test-case-meta">{item.case_id} · {pathLabel(item.path, copy)}</span>
        <span className="sr-only">{copy[caseState(run, item)]}</span>
      </button>
      {media(item)}
      <CaseStatus run={run} item={item} copy={copy} />
      <ChevronRight size={16} aria-hidden="true" />
    </div>;
  }

  function count(name: Section): number {
    return name === "cases" ? cases.length : detail[name].length;
  }

  return <section className="auto-test-panels" aria-label={copy.results}>
    <div className="auto-test-panel-header">
      {tabbed ? <div className="auto-test-tabs" role="tablist" aria-label={copy.results} ref={tabs}>
        {available.map((name, index) => (
          <button key={name} type="button" id={`auto-test-tab-${name}`} role="tab"
            aria-controls={`auto-test-panel-${name}`} aria-selected={name === current} tabIndex={name === current ? 0 : -1}
            onClick={() => setSelected(name)} onKeyDown={event => navigate(event, index)}>
            {copy[name]}<span className="auto-test-count">{count(name)}</span>
          </button>
        ))}
      </div> : <h2>{copy[current]}<span className="auto-test-count">{count(current)}</span></h2>}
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
          const linked = detail.cases.filter(item => !item.superseded_by && item.ac_refs.includes(criterion.id));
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
