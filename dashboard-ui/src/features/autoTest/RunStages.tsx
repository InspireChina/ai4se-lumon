import { duration, stageDuration } from "../../shared/duration";
import type { AutoTestRun } from "../../shared/types";
import { WorkflowStage, type StageState } from "../../shared/WorkflowStage";
import type { Copy } from "./autoTestLabels";
import { stages } from "./reportStatus";

export function runDuration(run: AutoTestRun, now: number): string {
  // Recovery time is not the time the worker stopped.
  if (run.status === "interrupted" && run.phase !== "finished") return "—";
  const end = run.status === "running" ? now : Date.parse(run.finished_at ?? "");
  return duration(run.started_at, end, "—");
}

function stageState(run: AutoTestRun | undefined, index: number, current: number): StageState {
  if (!run) return "pending";
  if (run.status === "completed") {
    if (stages[index] !== "testing") return "complete";
    if (run.counts.failed) return "failed";
    if (run.pending_questions?.length || run.manual_count || run.counts.blocked || run.counts.not_run) return "blocked";
    return "complete";
  }
  // Some terminal receipts only say "finished". Do not guess where the run stopped.
  if (index < current) return "complete";
  if (index !== current) return "pending";
  if (run.status === "blocked") return "blocked";
  if (run.status !== "running") return "stopped";
  return run.stopping ? "pending" : "running";
}

export function RunStages({ run, copy, now }: {
  run?: AutoTestRun; copy: Copy; now: number;
}): React.JSX.Element {
  const timings = run?.stage_timings ?? [];
  const phase = timings.at(-1)?.stage ?? run?.phase;
  const current = stages.findIndex(stage => stage === phase);
  return <ol className="delivery-stages auto-test-stages" aria-label={copy.progress}>
    {stages.map((stage, index) => {
      const active = run?.status === "running" && current === index;
      const timing = timings.find(entry => entry.stage === stage);
      const pending = current >= 0 && index > current;
      const elapsed = stageDuration(timing, active ? now : undefined, copy.notRecorded);
      return <WorkflowStage key={stage} label={copy[stage]} current={active}
        duration={run && !pending ? elapsed : undefined} state={stageState(run, index, current)} />;
    })}
  </ol>;
}
