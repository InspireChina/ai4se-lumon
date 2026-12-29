import type { AutoTestCaseDetail, AutoTestRun } from "../../shared/types";
import { outcomes, type Copy } from "./autoTestLabels";

export const stages = ["preflight", "claiming", "preparing", "testing"] as const;
export const caseStates = ["activeData", "active", "queued", ...outcomes] as const;
export type CaseState = (typeof caseStates)[number];

export function caseTitle({ case_id, title }: Pick<AutoTestCaseDetail, "case_id" | "title">): string {
  // Older plans sometimes repeat the visible case number in the title.
  return title.startsWith(`${case_id} `) ? title.slice(case_id.length).trim() || title : title;
}

export function pathLabel(path: string, copy: Copy): string {
  const labels: Record<string, string> = copy.paths;
  return Object.hasOwn(labels, path) ? labels[path] : path;
}

export function phaseLabel(run: AutoTestRun, copy: Copy): string {
  if (run.status !== "running") return "";
  const phase = stages.find(stage => stage === run.phase);
  return phase ? copy[phase] : "";
}

function activeState(run: AutoTestRun): CaseState {
  return run.phase === "preparing" ? "activeData" : "active";
}

// The runner records not_run until the case has a verdict, even while it is working on it.
export function caseState(run: AutoTestRun, item: AutoTestCaseDetail): CaseState {
  if (item.status !== "not_run" || run.status !== "running") return item.status;
  return item.case_id === run.current_case_id ? activeState(run) : "queued";
}

export function caseTotals(run: AutoTestRun, cases: AutoTestCaseDetail[] = []): Partial<Record<CaseState, number>> {
  const totals: Partial<Record<CaseState, number>> = {};
  if (cases.length) {
    for (const item of cases) {
      const state = caseState(run, item);
      totals[state] = (totals[state] ?? 0) + 1;
    }
    return totals;
  }
  // History provides counts only. At most one pending case is currently being processed.
  const { not_run, ...recorded } = run.counts;
  if (!not_run || run.status !== "running") return run.counts;
  const active = run.current_case_id ? 1 : 0;
  return { ...recorded, queued: not_run - active, [activeState(run)]: active };
}

// The runner reports the first step of each consecutive group on the same target.
export function activeSteps(run: AutoTestRun, item?: AutoTestCaseDetail): { first: number; last: number } | undefined {
  const first = run.current_step;
  if (run.status !== "running" || run.stopping || run.phase !== "testing" || !first || !run.total_steps
    || first < 1 || first > run.total_steps || (item && item.case_id !== run.current_case_id)) return;
  let last = first;
  const start = item?.steps[first - 1];
  if (item && start && item.steps.length === run.total_steps) {
    while (last < item.steps.length) {
      const next = item.steps[last];
      if (next.platform !== start.platform || next.target !== start.target) break;
      last++;
    }
  }
  return { first, last };
}
