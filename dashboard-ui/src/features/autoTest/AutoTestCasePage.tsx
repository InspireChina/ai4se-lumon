import {
  Ban, ChevronLeft, ChevronRight, CircleCheck, CircleDashed, CircleX,
  Clock3, Database, Eye, LoaderCircle, X,
} from "lucide-react";
import { useLayoutEffect, useRef, type ReactNode } from "react";
import { DashboardIcon } from "../../shared/DashboardIcon";
import { useI18n } from "../../shared/i18n";
import type { AutoTestCaseDetail, AutoTestRun, AutoTestRunDetail } from "../../shared/types";
import { platformNames, testTargetLabel } from "../settings/platformLabels";
import type { Copy } from "./autoTestLabels";
import { activeSteps, caseState, caseTitle, pathLabel } from "./reportStatus";
import "./autoTestCase.css";

export const caseIcons = {
  passed: CircleCheck, failed: CircleX, blocked: Ban, review: Eye, not_run: CircleDashed,
  active: LoaderCircle, activeData: Database, queued: Clock3,
};

export function CaseStatus({ run, item, copy, verdict }: {
  run: AutoTestRun; item: AutoTestCaseDetail; copy: Copy; verdict?: boolean;
}): React.JSX.Element {
  const status = caseState(run, item);
  const outcome = verdict && status === "review" ? copy.manualReview : copy[status];
  const label = item.simulated ? `Mock · ${outcome}` : outcome;
  const Icon = caseIcons[status];
  return <span className={`auto-test-case-status is-${status}`}>
    <Icon size={15} aria-hidden="true" /><span>{label}</span>
  </span>;
}

export function caseTargets(item: AutoTestCaseDetail): string[] {
  if (!item.targets?.length) return item.platforms.map(platform => platformNames[platform]);
  return item.targets.map(([platform, name]) => [platformNames[platform], name].filter(Boolean).join(" · "));
}

function cleanText(text: string | undefined): string {
  const value = (text ?? "").trim();
  return /^[-–—]+$/.test(value) ? "" : value;
}

function observedText(item: AutoTestCaseDetail): string {
  for (let i = item.observations.length - 1; i >= 0; i--) {
    const text = item.observations[i].actual.trim();
    if (text) return text;
  }
  return "";
}

type CaseHeader = Pick<AutoTestCaseDetail, "case_id" | "title" | "ac_refs">;
export type ManualEntry = CaseHeader & { check: NonNullable<AutoTestRunDetail["manual_checks"]>[number] };

export function ManualCasePage({ item, cases, detail, copy, onSelectCase }: {
  item: ManualEntry; cases: ManualEntry[]; detail: AutoTestRunDetail; copy: Copy;
  onSelectCase: (id?: string) => void;
}): React.JSX.Element {
  const { check } = item;
  return <CaseDrawer item={item} cases={cases} detail={detail} copy={copy} onSelectCase={onSelectCase}
    facts={<>
      {"primary_platform" in check && <>
        <span><DashboardIcon name={check.primary_platform} size={15} />{platformNames[check.primary_platform]} · {check.target}</span>
        <span>{check.environment}</span>
      </>}
      {copy.pendingManual}
    </>}>
    {"action" in check ? <section><h2>{copy.expected}</h2><p>{check.expected}</p></section> : <>
      <section className="auto-test-case-context">
        <div><h2>{copy.manualReason}</h2><p>{check.reason}</p></div>
        <div><h2>{copy.preconditions}</h2><p>{check.preconditions.join("\n")}</p></div>
        <div><h2>{copy.testData}</h2><p>{check.test_data.join("\n")}</p></div>
      </section>
      <section className="auto-test-case-steps">
        <h2>{copy.steps}</h2>
        <ol>{check.steps.map((step, index) => {
          const platform = step.platform ?? check.primary_platform;
          const changed = platform !== check.primary_platform || (step.target && step.target !== check.target);
          return <li key={index}><div>
            {changed && <strong>{[platformNames[platform], step.target].filter(Boolean).join(" · ")}</strong>}
            <p>{step.action}</p>
            <p><strong>{copy.expected}</strong> {step.expected}</p>
          </div></li>;
        })}</ol>
      </section>
    </>}
  </CaseDrawer>;
}

function CaseDrawer({ item, cases, detail, copy, onSelectCase, children, facts, diagnostics }: {
  item: CaseHeader; cases: CaseHeader[]; detail: AutoTestRunDetail; copy: Copy;
  onSelectCase: (id?: string) => void; children: ReactNode; facts: ReactNode; diagnostics?: ReactNode;
}): React.JSX.Element {
  const { t } = useI18n();
  const dialog = useRef<HTMLDialogElement>(null);
  const title = useRef<HTMLHeadingElement>(null);
  const index = cases.indexOf(item);

  useLayoutEffect(() => {
    const panel = dialog.current!;
    if (panel.showModal) panel.showModal();
    else panel.setAttribute("open", "");
    return () => panel.close?.();
  }, []);

  useLayoutEffect(() => {
    title.current?.focus({ preventScroll: true });
  }, [item.case_id]);

  return <dialog ref={dialog} className="auto-test-case-view" aria-labelledby="auto-test-case-title"
    onClick={event => { if (event.target === event.currentTarget) onSelectCase(); }}
    onCancel={event => {
      if (event.target !== event.currentTarget) return;
      event.preventDefault();
      onSelectCase();
    }}
    onKeyDown={event => {
      if (event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
      if (!(event.target instanceof Element) || event.target.closest("dialog") !== dialog.current) return;
      if (event.target.closest("select")) return;
      if (event.key === "Escape") { event.preventDefault(); onSelectCase(); }
      if (event.key === "ArrowLeft" && index > 0) onSelectCase(cases[index - 1].case_id);
      if (event.key === "ArrowRight" && index + 1 < cases.length) onSelectCase(cases[index + 1].case_id);
    }}>
    <div className="auto-test-case-pager">
      <select value={item.case_id} aria-label={copy.cases} onChange={event => onSelectCase(event.target.value)}>
        {cases.map(entry => <option key={entry.case_id} value={entry.case_id}>{entry.case_id}</option>)}
      </select>
      <button type="button" aria-label={copy.previousCase} title={copy.previousCase} disabled={index === 0}
        onClick={() => onSelectCase(cases[index - 1].case_id)}><ChevronLeft size={17} aria-hidden="true" /></button>
      <button type="button" aria-label={copy.nextCase} title={copy.nextCase} disabled={index === cases.length - 1}
        onClick={() => onSelectCase(cases[index + 1].case_id)}><ChevronRight size={17} aria-hidden="true" /></button>
      <button className="auto-test-back" type="button" aria-label={t("app.close")} onClick={() => onSelectCase()}>
        <X size={17} aria-hidden="true" />
      </button>
    </div>
    <div className="auto-test-case-info" key={item.case_id}>
      <header className="auto-test-case-heading">
        <h1 ref={title} id="auto-test-case-title" tabIndex={-1}>{caseTitle(item)}</h1>
        <div className="auto-test-case-facts">{facts}</div>
      </header>
      {children}
      {item.ac_refs.length > 0 && <section className="auto-test-case-criteria">
        <h2>{copy.criteria}</h2>
        <dl>{item.ac_refs.map(id => {
          const criterion = detail.criteria.find(entry => entry.id === id);
          return <div key={id}><dt>{id}</dt><dd>{criterion?.quote}
            {criterion?.gap && <p>{criterion.gap}</p>}
          </dd></div>;
        })}</dl>
      </section>}
      {diagnostics}
    </div>
  </dialog>;
}

export function AutoTestCasePage({ item, cases, detail, run, copy, date, onSelectCase, children, evidence, diagnostics }: {
  item: AutoTestCaseDetail; cases: AutoTestCaseDetail[]; detail: AutoTestRunDetail; run: AutoTestRun; copy: Copy;
  date: Intl.DateTimeFormat; onSelectCase: (id?: string) => void; children: ReactNode;
  evidence: (step: number) => ReactNode; diagnostics: ReactNode;
}): React.JSX.Element {
  const { locale } = useI18n();
  const targets = caseTargets(item);
  const steps = activeSteps(run, item);
  const preconditions = cleanText(item.preconditions);
  const testData = cleanText(item.test_data);
  const observed = observedText(item);

  return <CaseDrawer item={item} cases={cases} detail={detail} copy={copy} onSelectCase={onSelectCase}
    diagnostics={diagnostics} facts={<>
      <span><DashboardIcon name={item.primary_platform} size={15} />{targets.join(", ")}</span>
      {item.path && <span>{pathLabel(item.path, copy)}</span>}
      <time dateTime={run.started_at}>{date.format(new Date(run.started_at))}</time>
    </>}>
    <section className="auto-test-case-outcome">
      <div><h2>{copy.expected}</h2><CaseStatus run={run} item={item} copy={copy} verdict /></div>
      <p>{item.expected}</p>
      {observed && <div className="auto-test-case-observed">
        <h3>{copy.observed}</h3>
        <p>{observed}</p>
      </div>}
      {children}
    </section>
    {(preconditions || testData) && <section className="auto-test-case-context">
      {preconditions && <div><h2>{copy.preconditions}</h2><p>{preconditions}</p></div>}
      {testData && <div><h2>{copy.testData}</h2><p>{testData}</p></div>}
    </section>}
    {item.steps.length > 0 && <section className="auto-test-case-steps">
      <h2>{copy.steps}</h2>
      <ol>{item.steps.map((step, i) => <li key={i}
        className={steps && i + 1 >= steps.first && i + 1 <= steps.last ? "is-active" : undefined}>
        <div>
          {targets.length > 1 && <strong>{testTargetLabel(step.platform, step.target, locale)}</strong>}
          <p>{step.action}</p>
          {evidence(i + 1)}
        </div>
      </li>)}</ol>
    </section>}
    {evidence(0)}
  </CaseDrawer>;
}
