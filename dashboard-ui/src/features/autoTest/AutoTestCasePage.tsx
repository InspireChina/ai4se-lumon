import {
  ArrowLeft, ArrowUpRight, Ban, ChevronDown, ChevronLeft, ChevronRight, CircleCheck, CircleDashed, CircleX,
  Clock3, Database, Eye, LoaderCircle, Route,
} from "lucide-react";
import { useLayoutEffect, useRef, type ReactNode } from "react";
import { DashboardIcon } from "../../shared/DashboardIcon";
import { useI18n } from "../../shared/i18n";
import type { AutoTestCaseDetail, AutoTestRun, AutoTestRunDetail } from "../../shared/types";
import { platformNames, testTargetLabel } from "../settings/platformLabels";
import type { Copy } from "./autoTestLabels";
import { activeSteps, caseState, caseTitle, pathLabel } from "./reportStatus";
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

export function AutoTestCasePage({ item, cases, detail, run, copy, onSelectCase, children, evidence, diagnostics }: {
  item: AutoTestCaseDetail; cases: AutoTestCaseDetail[]; detail: AutoTestRunDetail; run: AutoTestRun; copy: Copy;
  onSelectCase: (id?: string) => void; children: ReactNode; evidence: ReactNode; diagnostics: ReactNode;
}): React.JSX.Element {
  const { locale } = useI18n();
  const title = useRef<HTMLHeadingElement>(null);
  const index = cases.indexOf(item);
  const targets = caseTargets(item);
  const steps = activeSteps(run, item);
  const single = item.observations.length === 1 ? item.observations[0] : undefined;
  const simple = single && targets.length === 1 && single.platform === item.primary_platform
    && (!single.target || single.target === item.targets?.[0]?.[1]);

  useLayoutEffect(() => {
    title.current?.focus({ preventScroll: true });
    if (window.scrollY) window.scrollTo(0, 0);
  }, [item.case_id]);

  return <div className="auto-test-case-view" onKeyDown={event => {
    if (event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
    if (event.target instanceof Element && event.target.closest("dialog")) return;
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
        <section className="auto-test-case-outcome">
          {children}
          <div className="auto-test-comparison">
            <section><h2>{copy.expected}</h2><p>{item.expected}</p></section>
            {item.observations.length > 0 && <section className="auto-test-observations">
              <h2>{copy.observed}
                {simple && <span className={single.matched ? "is-matched" : "is-unmatched"}>
                  {single.matched ? copy.matched : copy.unmatched}
                </span>}
              </h2>
              {item.observations.map((observation, i) => (
                <div key={i}>
                  {!simple && <strong>
                    {testTargetLabel(observation.platform, observation.target, locale)}
                    <span className={observation.matched ? "is-matched" : "is-unmatched"}>
                      {observation.matched ? copy.matched : copy.unmatched}
                    </span>
                  </strong>}
                  {observation.expected && observation.expected !== item.expected &&
                    <p className="auto-test-check-expected">{copy.expected} · {observation.expected}</p>}
                  <p>{/\n|Traceback|Exception|Error:|\bat \S+\(|timed out|Test data unavailable/i.test(observation.actual)
                    ? copy.diagnostics : observation.actual}</p>
                </div>
              ))}
            </section>}
          </div>
          <div className="auto-test-case-actions">{diagnostics}{evidence}</div>
        </section>
        <div className="auto-test-case-info" key={item.case_id}>
          {item.steps.length > 0 && <details className="auto-test-case-steps" open={Boolean(steps)}>
            <summary>{copy.steps}<span className="auto-test-count">{item.steps.length}</span><ChevronDown size={16} aria-hidden="true" /></summary>
            <ol>{item.steps.map((step, i) => <li key={i}
              className={steps && i + 1 >= steps.first && i + 1 <= steps.last ? "is-active" : undefined}>
              {targets.length > 1 && <strong>{testTargetLabel(step.platform, step.target, locale)}</strong>}
              <p>{step.action}</p>
            </li>)}</ol>
          </details>}
          {item.ac_refs.length > 0 && <details className="auto-test-case-criteria">
            <summary>{copy.criteria}<ChevronDown size={16} aria-hidden="true" /></summary>
            <dl>{item.ac_refs.map(id => {
              const criterion = detail.criteria.find(entry => entry.id === id);
              return <div key={id}><dt>{id}</dt><dd>{criterion?.quote}
                {criterion?.gap && <p>{criterion.gap}</p>}
              </dd></div>;
            })}</dl>
          </details>}
          {!!item.capability_checks?.length && <details className="auto-test-case-steps">
            <summary>{copy.capabilityChecks}<ChevronDown size={16} aria-hidden="true" /></summary>
            <ol>{item.capability_checks.map((check, i) => <li key={i}><p>{check}</p></li>)}</ol>
          </details>}
          {(item.preconditions || item.test_data) && <details>
            <summary>{[item.preconditions && copy.preconditions, item.test_data && copy.testData].filter(Boolean).join(" · ")}
              <ChevronDown size={16} aria-hidden="true" />
            </summary>
            <div className="auto-test-case-setup">
              {item.preconditions && <section><h2>{copy.preconditions}</h2><p>{item.preconditions}</p></section>}
              {item.test_data && <section><h2>{copy.testData}</h2><p>{item.test_data}</p></section>}
            </div>
          </details>}
        </div>
      </div>
    </div>
  </div>;
}
