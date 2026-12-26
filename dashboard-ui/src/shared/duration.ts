import type { StageTiming } from "./types";

export function duration(start: string, end: number, missing: string): string {
  return formatMilliseconds(end - Date.parse(start), missing);
}

function formatMilliseconds(milliseconds: number, missing: string): string {
  if (!Number.isFinite(milliseconds) || milliseconds < 0) return missing;
  if (milliseconds < 1000) return "<1s";
  return formatSeconds(Math.floor(milliseconds / 1000));
}

export function formatSeconds(seconds: number): string {
  return seconds < 60 ? `${seconds}s` : `${Math.floor(seconds / 60)}m ${String(seconds % 60).padStart(2, "0")}s`;
}

export function stageDuration(timing: StageTiming | StageTiming[] | undefined, liveNow: number | undefined, missing: string): string {
  if (!timing) return missing;
  // A stage can be revisited after verification. Round once after adding all visits.
  const visits = Array.isArray(timing) ? timing : [timing];
  if (!visits.length) return missing;
  let elapsed = 0;
  for (const visit of visits) {
    const end = visit.finished_at ? Date.parse(visit.finished_at) : liveNow;
    if (end === undefined) return missing;
    const interval = end - Date.parse(visit.started_at);
    if (interval < 0) return missing;
    elapsed += interval;
  }
  return formatMilliseconds(elapsed, missing);
}
