import {
  ArrowLeft, ArrowUpRight, Ban, ChevronLeft, ChevronRight, CircleCheck, CircleDashed, CircleX,
  Clock3, Database, Eye, LoaderCircle, Route,
} from "lucide-react";
import { useLayoutEffect, useRef, type ReactNode } from "react";
import { DashboardIcon } from "../../shared/DashboardIcon";
import { useI18n } from "../../shared/i18n";
import type { AutoTestCaseDetail, AutoTestRun, AutoTestRunDetail } from "../../shared/types";
import { platformNames, testTargetLabel } from "../settings/platformLabels";
import type { Copy } from "./autoTestLabels";
import { caseState, caseTitle, pathLabel } from "./reportStatus";
import "./autoTestCase.css";

const caseIcons = {
  passed: CircleCheck, failed: CircleX, blocked: Ban, review: Eye, not_run: CircleDashed,
  active: LoaderCircle, activeData: Database, queued: Clock3,
};

export function CaseStatus({ run, item, copy, compact }: {
  run: AutoTestRun; item: AutoTestCaseDetail; copy: Copy; compact?: boolean;
}): React.JSX.Element {
  const status = caseState(run, item);
  const label = item.simulated ? `Mock · ${copy[status]}` : copy[status];
  const Icon = caseIcons[status];
  return <span className={`auto-test-case-status is-${status}`} title={compact ? label : undefined}>
    <Icon size={15} aria-hidden="true" /><span className={compact ? "sr-only" : undefined}>{label}</span>
  </span>;
}

export function caseTargets(item: AutoTestCaseDetail): string[] {
  if (!item.targets?.length) return item.platforms.map(platform => platformNames[platform]);
  return item.targets.map(([platform, name]) => [platformNames[platform], name].filter(Boolean).join(" · "));
}

export function AutoTestCasePage({ item, cases, detail, run, copy, onSelectCase, children, evidence }: {
  item: AutoTestCaseDetail; cases: AutoTestCaseDetail[]; detail: AutoTestRunDetail; run: AutoTestRun; copy: Copy;
  onSelectCase: (id?: string) => void; children: ReactNode; evidence: ReactNode;
}): React.JSX.Element {
  const { locale } = useI18n();
  const title = useRef<HTMLHeadingElement>(null);
  const selectedRow = useRef<HTMLButtonElement>(null);
  const index = cases.indexOf(item);
  const targets = caseTargets(item);

  useLayoutEffect(() => {
    title.current?.focus({ preventScroll: true });
    if (window.scrollY) window.scrollTo(0, 0);
    const row = selectedRow.current;
    const list = row?.parentElement;
    if (row && list && list.scrollHeight > list.clientHeight) {
      list.scrollTop = row.offsetTop - (list.clientHeight - row.offsetHeight) / 2;
    }
  }, [item.case_id]);

  return <div className="auto-test-case-view" onKeyDown={event => {
    if (event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
    if (event.key === "Escape") onSelectCase();
    if (event.target !== title.current) return;
    if (event.key === "ArrowLeft" && index > 0) onSelectCase(cases[index - 1].case_id);
    if (event.key === "ArrowRight" && index + 1 < cases.length) onSelectCase(cases[index + 1].case_id);
  }}>
    <div className="auto-test-detail-meta">
      <button type="button" className="auto-test-back" onClick={() => onSelectCase()}>
        <ArrowLeft size={15} aria-hidden="true" />{copy.report}
      </button>
      <ChevronRight size={14} aria-hidden="true" />
      <a className="auto-test-issue-link auto-test-issue-key" href={`https://${detail.jira_site}/browse/${detail.issue_key}`}
        title={detail.issue_title} target="_blank" rel="noreferrer">
        {detail.issue_key}<ArrowUpRight size={13} aria-hidden="true" />
      </a>
      <ChevronRight size={14} aria-hidden="true" />
      <strong>{item.case_id}</strong>
      {cases.length > 1 && <div className="auto-test-case-pager">
        <button type="button" aria-label={copy.previousCase} title={copy.previousCase} disabled={index === 0}
          onClick={() => onSelectCase(cases[index - 1].case_id)}><ChevronLeft size={17} aria-hidden="true" /></button>
        <span>{index + 1} / {cases.length}</span>
        <button type="button" aria-label={copy.nextCase} title={copy.nextCase} disabled={index === cases.length - 1}
          onClick={() => onSelectCase(cases[index + 1].case_id)}><ChevronRight size={17} aria-hidden="true" /></button>
      </div>}
    </div>
    <header className="auto-test-case-heading">
      <h1 ref={title} id="auto-test-case-title" tabIndex={-1}>{caseTitle(item)}</h1>
      <div className="auto-test-case-facts">
        <CaseStatus run={run} item={item} copy={copy} />
        <span><DashboardIcon name={item.primary_platform} size={15} />{targets.join(", ")}</span>
        {item.path && <span><Route size={15} aria-hidden="true" />{pathLabel(item.path, copy)}</span>}
      </div>
    </header>
    <div className="auto-test-report">
      <div className="auto-test-report-main">
        {children}
        <section className="auto-test-case-outcome">
          <h2>{copy.expected}</h2>
          <p>{item.expected}</p>
          {item.observations.length > 0 && <section className="auto-test-observations">
            <h2>{copy.observed}</h2>
            {item.observations.map((observation, i) => {
              const Icon = observation.matched ? CircleCheck : CircleX;
              return <div key={i}>
                <strong className={observation.matched ? "is-matched" : "is-unmatched"}>
                  <Icon size={15} aria-hidden="true" />
                  {testTargetLabel(observation.platform, observation.target, locale)}
                  <span>{observation.matched ? copy.matched : copy.unmatched}</span>
                </strong>
                {observation.expected && observation.expected !== item.expected &&
                  <p className="auto-test-check-expected">{copy.expected} · {observation.expected}</p>}
                <p>{observation.actual}</p>
              </div>;
            })}
          </section>}
        </section>
        {(item.preconditions || item.test_data) && <div className="auto-test-case-setup">
          {item.preconditions && <section><h2>{copy.preconditions}</h2><p>{item.preconditions}</p></section>}
          {item.test_data && <section><h2>{copy.testData}</h2><p>{item.test_data}</p></section>}
        </div>}
        {item.steps.length > 0 && <section className="auto-test-case-steps">
          <h2>{copy.steps}<span className="auto-test-count">{item.steps.length}</span></h2>
          <ol>{item.steps.map((step, i) => <li key={i}>
            {targets.length > 1 && <strong>{testTargetLabel(step.platform, step.target, locale)}</strong>}
            <p>{step.action}</p>
          </li>)}</ol>
        </section>}
        {!!item.capability_checks?.length && <section className="auto-test-case-steps">
          <h2>{copy.capabilityChecks}</h2>
          <ol>{item.capability_checks.map((check, i) => <li key={i}><p>{check}</p></li>)}</ol>
        </section>}
        {item.ac_refs.length > 0 && <section className="auto-test-case-criteria">
          <h2>{copy.criteria}</h2>
          <dl>{item.ac_refs.map(id => {
            const criterion = detail.criteria.find(entry => entry.id === id);
            return <div key={id}><dt>{id}</dt><dd>{criterion?.quote}
              {criterion?.gap && <p>{criterion.gap}</p>}
            </dd></div>;
          })}</dl>
        </section>}
      </div>
      <aside className="auto-test-report-side auto-test-case-context">
        <nav aria-label={copy.cases}>
          <h2>{copy.cases}<span className="auto-test-count">{cases.length}</span></h2>
          <div className="auto-test-case-index">
            {cases.map(candidate => <button key={candidate.case_id} type="button"
              ref={candidate === item ? selectedRow : undefined} aria-current={candidate === item ? "page" : undefined}
              onClick={() => onSelectCase(candidate.case_id)}>
              <CaseStatus run={run} item={candidate} copy={copy} compact />
              <span><small>{candidate.case_id}</small>{caseTitle(candidate)}</span>
            </button>)}
          </div>
        </nav>
        {evidence}
      </aside>
    </div>
  </div>;
}
