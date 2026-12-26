import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { I18nProvider, translate } from "../../shared/i18n";
import type { ScanRun } from "../../shared/types";
import { ScanProgressPanel } from "./ScanProgressPanel";

const active: ScanRun = {
  run_id: "active", state: "running", phase: "review", started_at: "2026-10-24T00:00:00Z",
  finished_at: null, lookback_days: 7, repositories_scanned: 0, repositories_failed: 0,
  findings: [], failures: [], hook_results: [], html_available: false, pdf_available: false,
  duration_seconds: null,
};

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date("2026-10-24T00:00:10Z"));
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");
});

afterEach(() => {
  vi.restoreAllMocks(); vi.unstubAllGlobals(); vi.useRealTimers(); localStorage.clear();
});

it.each(["en", "zh-CN", "zh-TW"] as const)("tracks real phases and ticks elapsed time in %s", async (locale) => {
  localStorage.setItem("lumon.locale", locale);
  const container = document.createElement("div");
  const root = createRoot(container);
  async function render(run: ScanRun): Promise<void> {
    await act(async () => root.render(<I18nProvider><ScanProgressPanel run={run} loading={false} unavailable={false} onRefresh={vi.fn()} /></I18nProvider>));
  }
  try {
    await render({ ...active, stage_timings: [{ stage: "review", started_at: active.started_at, finished_at: null }] });
    const durations = () => Array.from(container.querySelectorAll(".delivery-stage-duration"), item => item.textContent);
    expect(durations()).toEqual(["10s"]);
    expect(container.querySelectorAll(".scan-stages li")).toHaveLength(3);
    const notification = () => container.querySelector(".scan-stages li:last-child")!;
    expect(notification().textContent).toContain(translate(locale, "autoScan.stage.feishu"));
    expect(container.querySelectorAll(".scan-stages .delivery-stage-dot")).toHaveLength(2);
    expect(container.querySelectorAll(".is-running")).toHaveLength(1);
    expect(container.querySelector("[aria-current=step]")?.textContent).toContain(translate(locale, "autoScan.stage.review"));
    expect(container.querySelector(".is-running .spin")).not.toBeNull();
    expect(container.querySelector(".scan-progress-duration")?.textContent).toBe("0m10s");
    await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
    expect(container.querySelector(".scan-progress-duration")?.textContent).toBe("0m11s");
    expect(durations()).toEqual(["11s"]);
    await render({ ...active, phase: "report", stage_timings: [
      { stage: "review", started_at: active.started_at, finished_at: "2026-10-24T00:00:08Z" },
      { stage: "report", started_at: "2026-10-24T00:00:08Z", finished_at: null },
    ] });
    expect(durations()).toEqual(["8s", "3s"]);
    expect(container.querySelectorAll(".is-complete")).toHaveLength(1);
    expect(container.querySelector("[aria-current=step]")?.textContent).toContain(translate(locale, "autoScan.stage.report"));
    const publishing: ScanRun = { ...active, phase: "publish", jira_results: [{
      repository: "app", finding_id: "missing-guard", status: "created", jira_key: "TEST-1",
      jira_url: "https://test.atlassian.net/browse/TEST-1", sprint_id: 10, detail: "Verified.",
    }] };
    await render(publishing);
    expect(container.querySelector("[aria-current=step]")?.textContent).toContain(translate(locale, "autoScan.stage.publish"));
    expect(container.querySelectorAll(".scan-stages li")).toHaveLength(4);
    expect(notification().querySelector(".delivery-stage-dot")).not.toBeNull();
    expect(container.querySelector(".scan-jira-links a")?.getAttribute("href")).toBe("https://test.atlassian.net/browse/TEST-1");
    await render({ ...publishing, phase: "completed", state: "completed_with_findings", hook_results: ["notification: sent"] });
    expect(container.querySelector(".scan-jira-links")).toBeNull();
    expect(container.textContent).not.toContain("TEST-1");
    expect(container.querySelectorAll(".scan-stages .is-complete")).toHaveLength(4);
    expect(notification().textContent).toContain(translate(locale, "autoScan.stage.feishu"));
    await render({ ...active, phase: "hooks" });
    expect(container.querySelectorAll(".is-complete")).toHaveLength(2);
    expect(container.querySelector("[aria-current=step]")?.textContent).toContain(translate(locale, "autoScan.stage.hooks"));
    await render({ ...active, phase: "completed", state: "completed", duration_seconds: 75, hook_results: ["notification: sent"] });
    expect(container.querySelectorAll(".is-complete")).toHaveLength(3);
    expect(container.querySelector(".is-running, [aria-current=step]")).toBeNull();
    expect(container.querySelector(".scan-progress-duration")?.textContent).toBe("1m15s");
    expect(durations()).toEqual(Array(3).fill(translate(locale, "autoScan.stage.notRecorded")));
    expect(vi.getTimerCount()).toBe(0);
    await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
    expect(container.querySelector(".scan-progress-duration")?.textContent).toBe("1m15s");
  } finally {
    await act(async () => root.unmount());
    expect(vi.getTimerCount()).toBe(0);
  }
});

it("keeps the measured times for each step, including optional Jira and failed notification attempts", async () => {
  localStorage.setItem("lumon.locale", "en");
  const container = document.createElement("div");
  const root = createRoot(container);
  const run: ScanRun = {
    ...active, state: "completed_with_failures", phase: "completed", duration_seconds: 75,
    failures: ["Jira Bugs: service unavailable"], hook_results: ["notification: failed: timeout"],
    stage_timings: [
      { stage: "review", started_at: active.started_at, finished_at: "2026-10-24T00:01:03Z" },
      { stage: "report", started_at: "2026-10-24T00:01:03Z", finished_at: "2026-10-24T00:01:03.800Z" },
      { stage: "publish", started_at: "2026-10-24T00:01:03.800Z", finished_at: "2026-10-24T00:01:08Z" },
      { stage: "feishu", started_at: "2026-10-24T00:01:09Z", finished_at: "2026-10-24T00:01:15Z" },
    ],
  };
  try {
    await act(async () => root.render(<I18nProvider><ScanProgressPanel run={run} loading={false} unavailable={false} onRefresh={vi.fn()} /></I18nProvider>));
    await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
    const times = (selector: string) => Array.from(container.querySelectorAll(selector), item => item.textContent);
    expect(times(".is-complete .delivery-stage-duration")).toEqual(["1m 03s", "<1s"]);
    expect(times(".is-failed .delivery-stage-duration")).toEqual(["4s", "6s"]);
    expect(vi.getTimerCount()).toBe(0);
  } finally {
    await act(async () => root.unmount());
  }
});

it("times a notification independently after a failed review and stops ticking on completion", async () => {
  const container = document.createElement("div");
  const root = createRoot(container);
  const run: ScanRun = { ...active, state: "failed", duration_seconds: 5, finished_at: "2026-10-24T00:00:05Z" };
  async function render(finished: string | null): Promise<void> {
    const snapshot: ScanRun = {
      ...run, hook_results: finished ? ["notification: sent"] : [],
      stage_timings: [
        { stage: "review", started_at: active.started_at, finished_at: run.finished_at },
        { stage: "feishu", started_at: "2026-10-24T00:00:08Z", finished_at: finished },
      ],
    };
    await act(async () => root.render(<I18nProvider><ScanProgressPanel run={snapshot} loading={false} unavailable={false} onRefresh={vi.fn()} /></I18nProvider>));
  }
  try {
    await render(null);
    expect(container.querySelector(".is-failed .delivery-stage-duration")?.textContent).toBe("5s");
    expect(container.querySelector(".is-pending .delivery-stage-duration")).toBeNull();
    expect(container.querySelectorAll("[aria-current=step]")).toHaveLength(1);
    expect(container.querySelector(".is-running .delivery-stage-duration")?.textContent).toBe("2s");
    await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
    expect(container.querySelector(".is-running .delivery-stage-duration")?.textContent).toBe("3s");
    await render("2026-10-24T00:00:11Z");
    expect(container.querySelector(".is-complete .delivery-stage-duration")?.textContent).toBe("3s");
    expect(vi.getTimerCount()).toBe(0);
  } finally {
    await act(async () => root.unmount());
  }
});

it("never invents elapsed time for an interrupted, invalid or skipped stage", async () => {
  localStorage.setItem("lumon.locale", "en");
  const container = document.createElement("div");
  const root = createRoot(container);
  const run: ScanRun = {
    ...active, state: "failed", phase: "report", hook_results: ["notification: skipped: webhook disabled"],
    stage_timings: [
      { stage: "review", started_at: active.started_at, finished_at: "2026-10-23T00:00:10Z" },
      { stage: "report", started_at: "2026-10-24T00:00:08Z", finished_at: null },
    ],
  };
  try {
    await act(async () => root.render(<I18nProvider><ScanProgressPanel run={run} loading={false} unavailable={false} onRefresh={vi.fn()} /></I18nProvider>));
    await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
    expect(Array.from(container.querySelectorAll(".delivery-stage-duration"), item => item.textContent)).toEqual(["Not recorded", "Not recorded"]);
    expect(container.querySelector(".is-skipped .delivery-stage-duration")).toBeNull();
    expect(vi.getTimerCount()).toBe(0);
  } finally {
    await act(async () => root.unmount());
  }
});

it.each([
  ["completed", "completed", ["notification: failed: private detail"], "is-failed", "Feishu notification failed"],
  ["completed", "completed", ["notification: skipped: webhook disabled"], "is-skipped", "Feishu notification skipped"],
  ["completed", "completed", ["notification: skipped: webhook not configured"], "is-skipped", "Feishu notification skipped"],
  ["stopped", "review", [], "is-skipped", "Feishu notification skipped"],
  ["completed", "completed", [], "is-unknown", "Not recorded"],
  ["completed", "completed", ["completed: other hook"], "is-unknown", "Not recorded"],
  ["failed", "review", ["notification: sent"], "is-complete", "Send Feishu notification"],
] as const)("shows the Feishu outcome separately for %s at %s with %j", async (state, phase, hooks, status, label) => {
  localStorage.setItem("lumon.locale", "en");
  const container = document.createElement("div");
  const root = createRoot(container);
  const run = { ...active, state, phase, hook_results: [...hooks] };
  try {
    await act(async () => root.render(<I18nProvider><ScanProgressPanel run={run} loading={false} unavailable={false} onRefresh={vi.fn()} /></I18nProvider>));
    const stages = container.querySelectorAll(".scan-stages li");
    expect(stages).toHaveLength(3);
    expect(stages[2].classList.contains(status)).toBe(true);
    expect(stages[2].textContent).toContain(label);
    expect(stages[2].outerHTML).not.toContain("private detail");
    expect(stages[0].classList.contains("is-complete")).toBe(state === "completed");
    expect(stages[1].classList.contains("is-complete")).toBe(state === "completed");
    expect(container.querySelector(".status-pill")?.textContent).toBe(translate("en", `autoScan.${state}`));
  } finally {
    await act(async () => root.unmount());
  }
});

it.each([
  ["failed", "report", 1, "status-danger"],
  ["completed_with_failures", "completed", 1, "status-warning"],
] as const)("keeps %s distinct from successful completion", async (state, phase, completed, tone) => {
  const container = document.createElement("div");
  const root = createRoot(container);
  try {
    await act(async () => root.render(<I18nProvider><ScanProgressPanel run={{ ...active, state, phase, failures: ["Review incomplete"], duration_seconds: 12 }} loading={false} unavailable={false} onRefresh={vi.fn()} /></I18nProvider>));
    expect(container.querySelectorAll(".is-complete")).toHaveLength(completed);
    expect(container.querySelector(".is-running, .spin")).toBeNull();
    expect(container.querySelector(`.status-pill.${tone}`)?.getAttribute("title")).toBe("Review incomplete");
    const details = container.querySelector<HTMLDetailsElement>(".scan-failure-details");
    expect(details?.open).toBe(true);
    expect(details?.querySelector("li")?.textContent).toBe("Review incomplete");
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(vi.getTimerCount()).toBe(0);
  } finally {
    await act(async () => root.unmount());
  }
});

it.each(["en", "zh-CN", "zh-TW"] as const)("shows all recorded reasons safely and handles missing details in %s", async (locale) => {
  localStorage.setItem("lumon.locale", locale);
  const container = document.createElement("div");
  const root = createRoot(container);
  const reasons = ["app: repository review timed out\nRetry was not attempted", "PDF report: <script>alert('test')</script>"];
  async function render(run: ScanRun): Promise<void> {
    await act(async () => root.render(<I18nProvider><ScanProgressPanel run={run} loading={false} unavailable={false} onRefresh={vi.fn()} /></I18nProvider>));
  }
  try {
    await render({ ...active, state: "completed_with_failures", phase: "completed", failures: reasons });
    expect(container.querySelector(".scan-failure-details summary")?.textContent).toBe(translate(locale, "autoScan.failureDetails"));
    expect(Array.from(container.querySelectorAll(".scan-failure-details li"), (item) => item.textContent)).toEqual(reasons);
    expect(container.querySelector("script")).toBeNull();
    await render({ ...active, state: "failed", failures: [" "] });
    expect(container.querySelector(".scan-failure-details p")?.textContent).toBe(translate(locale, "autoScan.failureReasonUnavailable"));
    await render({ ...active, state: "completed", phase: "completed" });
    expect(container.querySelector(".scan-failure-details")).toBeNull();
    await render(active);
    expect(container.querySelector(".scan-failure-details")).toBeNull();
  } finally {
    await act(async () => root.unmount());
  }
});

it("resumes the timer when a hidden page becomes visible and never fabricates unknown stage progress", async () => {
  const visibility = vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden");
  const container = document.createElement("div");
  const root = createRoot(container);
  try {
    await act(async () => root.render(<I18nProvider><ScanProgressPanel run={{ ...active, phase: "future-phase" }} loading={false} unavailable={false} onRefresh={vi.fn()} /></I18nProvider>));
    expect(container.querySelector(".is-complete, .is-running")).toBeNull();
    expect(container.querySelector(".scan-progress-duration")?.textContent).toBe("0m10s");
    await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
    expect(container.querySelector(".scan-progress-duration")?.textContent).toBe("0m10s");
    visibility.mockReturnValue("visible");
    await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
    expect(container.querySelector(".scan-progress-duration")?.textContent).toBe("0m16s");
  } finally {
    await act(async () => root.unmount());
    expect(vi.getTimerCount()).toBe(0);
  }
});

it("distinguishes empty history, loading and unavailable progress", async () => {
  localStorage.setItem("lumon.locale", "en");
  const container = document.createElement("div");
  const root = createRoot(container);
  try {
    for (const [loading, unavailable, label] of [
      [false, false, "No scans yet."], [true, false, "Loading scan history"],
      [false, true, "Scan progress could not be loaded"],
    ] as const) {
      await act(async () => root.render(<I18nProvider><ScanProgressPanel run={null} loading={loading} unavailable={unavailable} onRefresh={vi.fn()} /></I18nProvider>));
      expect(container.textContent).toContain(label);
      expect(container.querySelector(".scan-stages")).toBeNull();
    }
  } finally {
    await act(async () => root.unmount());
  }
});
