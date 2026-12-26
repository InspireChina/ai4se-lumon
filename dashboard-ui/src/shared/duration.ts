import type { StageTiming } from "./types";

export function duration(start: string, end: number, missing: string): string {
  const milliseconds = end - Date.parse(start);
  if (!Number.isFinite(milliseconds) || milliseconds < 0) return missing;
  if (milliseconds < 1000) return "<1s";
  return formatSeconds(Math.floor(milliseconds / 1000));
}

export function formatSeconds(seconds: number): string {
  return seconds < 60 ? `${seconds}s` : `${Math.floor(seconds / 60)}m ${String(seconds % 60).padStart(2, "0")}s`;
}

export function stageDuration(timing: StageTiming | undefined, liveNow: number | undefined, missing: string): string {
  if (!timing) return missing;
  const end = timing.finished_at ? Date.parse(timing.finished_at) : liveNow;
  return end === undefined ? missing : duration(timing.started_at, end, missing);
}
