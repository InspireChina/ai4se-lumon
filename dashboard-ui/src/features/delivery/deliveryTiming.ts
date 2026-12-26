import type { DeliveryActivity, DeliveryPoll, DeliveryRun, StageTiming } from "../../shared/types";

export const stages = ["discover", "claim", "implementation", "verification", "handoff"] as const;
type Stage = typeof stages[number];

export function deliveryStage(phase: string): Stage | undefined {
  return phase === "publish" ? "handoff" : stages.find(stage => stage === phase);
}

export function progressStage(event: DeliveryActivity): Stage | undefined {
  if (event.command || event.operation_id || event.exit_code != null || event.detail.startsWith("command execution:")) return;
  return deliveryStage(event.phase);
}

export function attemptStart(run: DeliveryRun, polls: DeliveryPoll[]): string {
  if (run.attempt_started_at) return run.attempt_started_at;
  // Older first attempts stored the start of discovery only on the parent poll.
  if ((run.attempt ?? 1) === 1 && !run.stage_timings?.length && run.poll_id) {
    const poll = polls.find(item => item.run_id === run.poll_id);
    if (poll && Date.parse(poll.started_at) < Date.parse(run.started_at)) return poll.started_at;
  }
  return run.started_at;
}

export function deliveryTimings(run: DeliveryRun, activity: DeliveryActivity[], start: string): StageTiming<Stage>[] {
  if (run.stage_timings?.length) return run.stage_timings;
  if ((run.attempt ?? 1) > 1 && !run.attempt_started_at) return [];

  const timings: StageTiming<Stage>[] = [];
  if (Date.parse(start) < Date.parse(run.started_at)) {
    timings.push({ stage: "discover", started_at: start, finished_at: run.started_at });
  }
  const from = Date.parse(run.attempt_started_at ?? run.started_at);
  const end = run.finished_at ? Date.parse(run.finished_at) : Infinity;
  for (const event of activity) {
    const at = Date.parse(event.at);
    const stage = progressStage(event);
    // Terminal notifications occur after the receipt was closed. They never start a stage.
    if (!stage || !Number.isFinite(at) || at < from || at >= end) continue;
    const last = timings.at(-1);
    if (last?.stage === stage) continue;
    if (last && !last.finished_at) last.finished_at = event.at;
    const claimed = stage === "claim" && (run.attempt ?? 1) === 1 && (!last || last.stage === "discover");
    timings.push({ stage, started_at: claimed ? run.started_at : event.at, finished_at: null });
  }
  const last = timings.at(-1);
  if (last && !last.finished_at && last.stage === deliveryStage(run.phase)) last.finished_at = run.finished_at;
  return timings;
}
