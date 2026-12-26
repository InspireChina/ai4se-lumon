import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { dashboardApi } from "../../app/api";
import { I18nProvider } from "../../shared/i18n";
import type { ScanFinding, ScanRun } from "../../shared/types";
import { AutoScanPage } from "./AutoScanPage";

it.each(["en", "zh-CN", "zh-TW"] as const)("shows compact scan history with severity counts and readable durations in %s", async (locale) => {
  const durations: Array<[number | null, string]> = [
    [null, "—"],
    [0, "0m0s"],
    [59, "0m59s"],
    [60, "1m0s"],
    [733, "12m13s"],
    [934, "15m34s"],
    [528, "8m48s"],
    [1218, "20m18s"],
    [3600, "60m0s"],
    [7200, "120m0s"],
    [9000, "150m0s"],
  ];
  const runs = durations.map(([seconds], index): ScanRun => ({
    run_id: `scan-${index}`,
    state: seconds === null ? "running" : "completed",
    phase: seconds === null ? "review" : "completed",
    started_at: "2026-09-30T04:00:00Z",
    finished_at: seconds === null ? null : "2026-09-30T05:00:00Z",
    lookback_days: 7,
    repositories_scanned: 0,
    repositories_failed: 0,
    findings: [],
    failures: [],
    hook_results: [],
    html_available: false,
    pdf_available: false,
    duration_seconds: seconds,
  }));
  const interruptionReason = "Auto Scan was interrupted before completion.";
  runs[0] = { ...runs[0], state: "failed", failures: [interruptionReason] };
  const findings = ["Low", "High", "Medium", "High"].map((severity, index): ScanFinding => ({
    title: `Finding ${index}`,
    severity,
    repository: "example",
    impact: "",
    trigger: "",
    file: "",
    line_range: "",
    code_snippet: "",
    suggestion: "",
    root_cause: "",
    validation: "",
    issue_id: `issue-${index}`,
    issue_status: "open",
    pr_url: null,
  }));
  runs[1] = { ...runs[1], state: "completed_with_findings", findings, html_available: true, pdf_available: true };
  runs[2] = { ...runs[2], state: "completed_with_findings", findings: findings.filter((finding) => finding.severity === "High") };
  runs[10] = { ...runs[10], findings: [{ ...findings[0], issue_id: "old-only", title: "Finding from oldest scan" }] };
  const container = document.createElement("div");
  const root = createRoot(container);
  const listScans = vi.spyOn(dashboardApi, "listScans").mockResolvedValue(runs);
  try {
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
    localStorage.setItem("lumon.locale", locale);
    await act(async () => root.render(<I18nProvider><AutoScanPage
      workspaceId="workspace-id"
      onError={vi.fn()}
    /></I18nProvider>));
    const cells = container.querySelectorAll(".scan-history-table tbody td:nth-child(4)");
    expect(Array.from(cells, (cell) => cell.textContent)).toEqual(
      durations.slice(0, 10).map(([, label]) => label),
    );
    expect(container.querySelector(".settings-panel")).toBeNull();
    expect(container.querySelector(".page-heading")?.textContent).toBe("Auto Scan");
    expect(container.querySelector(".page-heading p")).toBeNull();
    expect(container.querySelector("#auto-scan-description")).toBeNull();
    expect(container.querySelector("#auto-scan-hooks")).toBeNull();
    expect(container.querySelector('[role="switch"]')).toBeNull();
    const history = container.querySelector(".scan-history-panel");
    expect(history?.closest<HTMLElement>('[role="tabpanel"]')?.hidden).toBe(true);
    await act(async () => container.querySelectorAll<HTMLButtonElement>('[role="tab"]')[1].click());
    expect(history?.closest<HTMLElement>('[role="tabpanel"]')?.hidden).toBe(false);
    const scrollRegion = history?.querySelector(".scan-history-scroll");
    expect(scrollRegion?.getAttribute("tabindex")).toBe("0");
    expect(scrollRegion?.getAttribute("role")).toBe("region");
    expect(scrollRegion?.getAttribute("aria-label")).toBe("Scan history");
    const interruptedStatus = history?.querySelector("tbody tr:first-child .status-pill");
    expect(interruptedStatus?.classList.contains("status-danger")).toBe(true);
    expect(interruptedStatus?.getAttribute("title")).toBe(interruptionReason);
    expect(history?.querySelector("details")).toBeNull();
    expect(history?.querySelectorAll("tbody tr")).toHaveLength(10);
    expect(container.querySelector(".scan-progress-panel .scan-failure-details")?.textContent).toContain(interruptionReason);
    expect(history?.querySelectorAll("h2")).toHaveLength(1);
    expect(history?.querySelector("h2")?.textContent).toBe("Scan history");
    expect(history?.querySelector(".eyebrow")).toBeNull();
    expect(history?.querySelector(".settings-description")).toBeNull();
    const findingCells = container.querySelectorAll(".scan-history-table tbody td:nth-child(3)");
    const labels = ["High", "Medium", "Low"];
    expect(Array.from(findingCells[1].querySelectorAll(".scan-severity"), (badge) => badge.textContent)).toEqual(
      [`${labels[0]}: 2`, `${labels[1]}: 1`, `${labels[2]}: 1`],
    );
    expect(findingCells[2].textContent).toBe(`${labels[0]}: 2`);
    expect(findingCells[0].textContent).toBe("—");
    expect(findingCells[3].textContent).toBe("—");
    const links = container.querySelectorAll<HTMLAnchorElement>(".scan-artifacts a");
    expect(Array.from(links, (link) => [link.textContent, link.getAttribute("href")])).toEqual([
      ["HTML", "/api/workspaces/workspace-id/scans/scan-1/artifacts/html"],
      ["PDF", "/api/workspaces/workspace-id/scans/scan-1/artifacts/pdf"],
    ]);
    expect(links[0].target).toBe("_blank");
    expect(links[0].rel).toContain("noreferrer");
    expect(links[0].hasAttribute("download")).toBe(false);
    const issues = container.querySelector(".scan-findings-panel");
    expect(issues?.textContent).toContain("Finding from oldest scan");
    expect(issues?.querySelectorAll("article")).toHaveLength(5);
    await act(async () => container.querySelector<HTMLButtonElement>(".scan-history-pagination button:last-child")!.click());
    expect(container.querySelectorAll(".scan-history-table tbody tr")).toHaveLength(1);
    expect(issues?.querySelectorAll("article")).toHaveLength(5);
  } finally {
    await act(async () => root.unmount());
    listScans.mockRestore();
    vi.unstubAllGlobals();
    localStorage.removeItem("lumon.locale");
  }
});

it("refreshes active scans, skips hidden tabs and backs off after completion", async () => {
  vi.useFakeTimers();
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  localStorage.setItem("lumon.locale", "en");
  const visibility = vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");
  const finding: ScanFinding = {
    title: "Previously recorded bug", severity: "Medium", repository: "app", impact: "Impact", trigger: "", file: "app.ts", line_range: "10", code_snippet: "", suggestion: "", root_cause: "", validation: "Original evidence", issue_id: "ISSUE-1", issue_status: "open", pr_url: null,
  };
  const original: ScanRun = {
    run_id: "discovery", state: "completed_with_findings", phase: "completed", started_at: "2026-10-01T00:00:00Z", finished_at: null, lookback_days: 7, repositories_scanned: 1, repositories_failed: 0, findings: [finding], failures: [], hook_results: [], html_available: false, pdf_available: false, duration_seconds: 10,
  };
  const active = { ...original, run_id: "recheck", state: "running" as const, findings: [] };
  const list = vi.spyOn(dashboardApi, "listScans").mockResolvedValue([active, original]);
  const container = document.createElement("div");
  const root = createRoot(container);
  const onError = vi.fn();
  try {
    await act(async () => root.render(<I18nProvider><AutoScanPage workspaceId="workspace-id" onError={onError} /></I18nProvider>));
    expect(list).toHaveBeenCalledTimes(1);
    visibility.mockReturnValue("hidden");
    await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
    expect(list).toHaveBeenCalledTimes(1);
    visibility.mockReturnValue("visible");
    list.mockResolvedValueOnce([
      { ...active, state: "completed", stage_timings: [{ stage: "feishu", started_at: new Date().toISOString(), finished_at: null }] },
      original,
    ]);
    await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
    expect(container.querySelector(".scan-stages .is-running")?.textContent).toContain("Send Feishu notification");
    expect(container.querySelector<HTMLButtonElement>(".scan-start")?.disabled).toBe(true);
    list.mockResolvedValue([
      { ...active, state: "completed" },
      { ...original, findings: [{ ...finding, issue_status: "resolved", validation: "Latest issue recheck: app.ts:10 prevents the original trigger; commit abc." }] },
    ]);
    await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
    expect(list).toHaveBeenCalledTimes(3);
    expect(container.querySelector<HTMLButtonElement>(".scan-start")?.disabled).toBe(false);
    expect(container.querySelectorAll(".scan-finding")).toHaveLength(0);
    expect(container.querySelector('.scan-finding-filters button[aria-pressed="true"]')?.textContent).toBe("Open 0");
    await act(async () => container.querySelectorAll<HTMLButtonElement>(".scan-finding-filters button")[2].click());
    expect(container.querySelector(".scan-finding-tags")?.textContent).toContain("Resolved");
    expect(container.querySelector(".scan-finding dl")?.textContent).toContain("Latest issue recheck");
    expect(container.querySelector(".scan-finding-ignore")).toBeNull();
    await act(async () => { await vi.advanceTimersByTimeAsync(6000); });
    expect(list).toHaveBeenCalledTimes(3);
    await act(async () => { await vi.advanceTimersByTimeAsync(9000); });
    expect(list).toHaveBeenCalledTimes(4);
    expect(onError).not.toHaveBeenCalled();
  } finally {
    await act(async () => root.unmount());
    expect(vi.getTimerCount()).toBe(0);
    vi.restoreAllMocks(); vi.unstubAllGlobals(); vi.useRealTimers(); localStorage.clear();
  }
});

it("discovers a newly requested scan while the start request is still pending", async () => {
  vi.useFakeTimers();
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  localStorage.setItem("lumon.locale", "en");
  vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");
  const list = vi.spyOn(dashboardApi, "listScans").mockResolvedValue([]);
  let finish!: (run: ScanRun) => void;
  const start = vi.spyOn(dashboardApi, "startScan").mockReturnValue(new Promise((resolve) => { finish = resolve; }));
  vi.spyOn(window, "confirm").mockReturnValue(true);
  const container = document.createElement("div");
  const root = createRoot(container);
  const active: ScanRun = {
    run_id: "new", state: "running", phase: "review", started_at: new Date().toISOString(),
    finished_at: null, lookback_days: 7, repositories_scanned: 0, repositories_failed: 0,
    findings: [], failures: [], hook_results: [], html_available: false, pdf_available: false,
    duration_seconds: null,
  };
  try {
    await act(async () => root.render(<I18nProvider><AutoScanPage workspaceId="workspace-id" onError={vi.fn()} /></I18nProvider>));
    const scan = container.querySelector<HTMLButtonElement>(".scan-start")!;
    expect(scan.classList.contains("button-primary")).toBe(true);
    expect(scan.disabled).toBe(false);
    await act(async () => scan.click());
    expect(start).toHaveBeenCalledTimes(1);
    list.mockResolvedValue([active]);
    await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
    expect(container.querySelector(".scan-progress-panel .is-running")).not.toBeNull();
    expect(scan.disabled).toBe(true);
    await act(async () => finish({ ...active, phase: "prepare" }));
    expect(scan.disabled).toBe(true);
    list.mockResolvedValue([{ ...active, state: "completed", phase: "completed", duration_seconds: 4 }]);
    await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
    expect(container.querySelector(".scan-progress-duration")?.textContent).toBe("0m4s");
    expect(container.querySelector(".scan-progress-panel .is-running")).toBeNull();
    expect(scan.disabled).toBe(false);
  } finally {
    await act(async () => root.unmount());
    expect(vi.getTimerCount()).toBe(0);
    vi.restoreAllMocks(); vi.unstubAllGlobals(); vi.useRealTimers(); localStorage.clear();
  }
});

it("prioritizes a running scan over newer history and refreshes without starting another scan", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  localStorage.setItem("lumon.locale", "en");
  const active: ScanRun = {
    run_id: "active", state: "running", phase: "report", started_at: "2026-10-24T00:00:00Z",
    finished_at: null, lookback_days: 7, repositories_scanned: 1, repositories_failed: 0,
    findings: [], failures: [], hook_results: [], html_available: false, pdf_available: false, duration_seconds: null,
  };
  const list = vi.spyOn(dashboardApi, "listScans").mockResolvedValue([
    { ...active, run_id: "newer", state: "completed", phase: "completed", started_at: "2026-10-25T00:00:00Z", duration_seconds: 10 }, active,
  ]);
  const start = vi.spyOn(dashboardApi, "startScan");
  const container = document.createElement("div");
  const root = createRoot(container);
  try {
    await act(async () => root.render(<I18nProvider><AutoScanPage workspaceId="workspace-id" onError={vi.fn()} /></I18nProvider>));
    expect(container.querySelector(".scan-progress-panel [aria-current=step]")?.textContent).toContain("Generate reports");
    await act(async () => container.querySelector<HTMLButtonElement>(".scan-progress-panel .panel-actions button:last-child")!.click());
    expect(list).toHaveBeenCalledTimes(2);
    expect(start).not.toHaveBeenCalled();
  } finally {
    await act(async () => root.unmount());
    vi.restoreAllMocks(); vi.unstubAllGlobals(); localStorage.clear();
  }
});

it("requests one stop and waits for the worker to report a stopped scan", async () => {
  vi.useFakeTimers();
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  localStorage.setItem("lumon.locale", "en");
  vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");
  const active: ScanRun = {
    run_id: "active", state: "running", phase: "review", started_at: new Date().toISOString(),
    finished_at: null, lookback_days: 7, repositories_scanned: 0, repositories_failed: 0,
    findings: [], failures: [], hook_results: [], html_available: false, pdf_available: false,
    duration_seconds: null, stopping: false,
  };
  const list = vi.spyOn(dashboardApi, "listScans").mockResolvedValue([active]);
  let accept!: (result: { accepted: boolean }) => void;
  const stop = vi.spyOn(dashboardApi, "stopScan").mockReturnValue(new Promise((resolve) => { accept = resolve; }));
  const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
  const container = document.createElement("div");
  const root = createRoot(container);
  try {
    await act(async () => root.render(<I18nProvider><AutoScanPage workspaceId="workspace-id" onError={vi.fn()} /></I18nProvider>));
    const button = container.querySelector<HTMLButtonElement>(".scan-progress-panel .panel-actions button")!;
    expect(button.textContent).toBe("Stop");
    await act(async () => button.click());
    expect(stop).not.toHaveBeenCalled();
    confirm.mockReturnValue(true);
    await act(async () => button.click());
    expect(stop).toHaveBeenCalledExactlyOnceWith("workspace-id", "active");
    expect(button.disabled).toBe(true);
    expect(button.textContent).toBe("Stopping…");
    await act(async () => accept({ accepted: true }));
    expect(button.disabled).toBe(true);
    expect(container.querySelector(".scan-progress-panel .status-pill.status-live")?.textContent).toContain("Live");
    list.mockResolvedValue([{ ...active, state: "stopped", stopping: null, duration_seconds: 12 }]);
    await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
    expect(container.querySelector(".scan-progress-panel .status-neutral")?.textContent).toBe("Stopped");
    expect(container.querySelectorAll(".scan-progress-panel .panel-actions button")).toHaveLength(1);
  } finally {
    await act(async () => root.unmount());
    vi.restoreAllMocks(); vi.unstubAllGlobals(); vi.useRealTimers(); localStorage.clear();
  }
});

it("does not offer a working stop control for scans started before stop support", async () => {
  const active: ScanRun = {
    run_id: "legacy", state: "running", phase: "review", started_at: new Date().toISOString(),
    finished_at: null, lookback_days: 7, repositories_scanned: 0, repositories_failed: 0,
    findings: [], failures: [], hook_results: [], html_available: false, pdf_available: false,
    duration_seconds: null, stopping: null,
  };
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  localStorage.setItem("lumon.locale", "en");
  const list = vi.spyOn(dashboardApi, "listScans").mockResolvedValue([active]);
  const container = document.createElement("div");
  const root = createRoot(container);
  try {
    await act(async () => root.render(<I18nProvider><AutoScanPage workspaceId="workspace-id" onError={vi.fn()} /></I18nProvider>));
    const button = container.querySelector<HTMLButtonElement>(".scan-progress-panel .panel-actions button")!;
    expect(button.disabled).toBe(true);
    expect(button.title).toContain("started before the update");
  } finally {
    await act(async () => root.unmount());
    list.mockRestore(); vi.unstubAllGlobals(); localStorage.clear();
  }
});

it("shows unavailable issues rather than an empty result when history loading fails", async () => {
  const container = document.createElement("div");
  const root = createRoot(container);
  const onError = vi.fn();
  const listScans = vi.spyOn(dashboardApi, "listScans").mockRejectedValue(new Error("private response"));
  try {
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
    localStorage.setItem("lumon.locale", "en");
    await act(async () => root.render(<I18nProvider><AutoScanPage workspaceId="workspace-id" onError={onError} /></I18nProvider>));
    const issues = container.querySelector(".scan-findings-panel");
    expect(issues?.textContent).toContain("Issues could not be loaded");
    expect(issues?.textContent).not.toContain("No issues match");
    expect(container.textContent).not.toContain("private response");
    expect(onError).toHaveBeenCalled();
  } finally {
    await act(async () => root.unmount());
    listScans.mockRestore();
    vi.unstubAllGlobals();
    localStorage.removeItem("lumon.locale");
  }
});

it("persists an ignore choice and replaces the displayed history with the server response", async () => {
  const finding: ScanFinding = {
    title: "Unnecessary issue", severity: "Medium", repository: "app", impact: "Impact", trigger: "", file: "", line_range: "", code_snippet: "", suggestion: "", root_cause: "", validation: "", issue_id: "one", issue_status: "open", pr_url: null,
  };
  const run: ScanRun = {
    run_id: "scan-1", state: "completed_with_findings", phase: "completed", started_at: "2026-10-22T00:00:00Z", finished_at: null, lookback_days: 7, repositories_scanned: 1, repositories_failed: 0, findings: [finding], failures: [], hook_results: [], html_available: false, pdf_available: false, duration_seconds: 10,
  };
  const list = vi.spyOn(dashboardApi, "listScans").mockResolvedValue([run]);
  const ignore = vi.spyOn(dashboardApi, "ignoreScanFinding").mockResolvedValue([{ ...run, findings: [{ ...finding, issue_status: "ignored" }] }]);
  const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
  const container = document.createElement("div");
  const root = createRoot(container);
  try {
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
    localStorage.setItem("lumon.locale", "en");
    await act(async () => root.render(<I18nProvider><AutoScanPage workspaceId="workspace-id" onError={vi.fn()} /></I18nProvider>));
    await act(async () => container.querySelector<HTMLButtonElement>(".scan-finding-ignore")!.click());
    expect(ignore).toHaveBeenCalledExactlyOnceWith("workspace-id", "scan-1", 0);
    expect(container.querySelectorAll(".scan-finding")).toHaveLength(0);
    await act(async () => container.querySelectorAll<HTMLButtonElement>(".scan-finding-filters button")[3].click());
    expect(container.querySelector(".scan-finding .status-pill")?.textContent).toBe("Ignored");
    const restore = container.querySelector<HTMLButtonElement>(".scan-finding-ignore")!;
    expect(restore.textContent).toBe("Unignore");
    ignore.mockResolvedValue([run]);
    await act(async () => restore.click());
    expect(ignore).toHaveBeenLastCalledWith("workspace-id", "scan-1", 0, false);
    expect(container.querySelector(".scan-finding")).toBeNull();
    await act(async () => container.querySelectorAll<HTMLButtonElement>(".scan-finding-filters button")[1].click());
    expect(container.querySelector(".scan-finding .status-pill")?.textContent).toBe("Open");
  } finally {
    await act(async () => root.unmount());
    list.mockRestore(); ignore.mockRestore(); confirm.mockRestore();
    vi.unstubAllGlobals(); localStorage.removeItem("lumon.locale");
  }
});

it("retries a pending publication and updates the issue's Jira link and validation", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  localStorage.setItem("lumon.locale", "en");
  const pending = {
    repository: "app", finding_id: "one", status: "unknown" as const, detail: "Timeout",
    jira_url: null, jira_key: null, sprint_id: null,
  };
  const finding: ScanFinding = {
    title: "Regression", severity: "High", repository: "app", impact: "Impact", trigger: "",
    file: "index.ts", line_range: "10", code_snippet: "", suggestion: "", root_cause: "",
    validation: "Reopened in scan 2. Branch: main. Commit: abc.", issue_id: "one",
    issue_status: "open", pr_url: null, jira_result: pending,
  };
  const run: ScanRun = {
    run_id: "scan-1", state: "completed_with_failures", phase: "completed", started_at: "2026-10-22T00:00:00Z",
    finished_at: null, lookback_days: 7, repositories_scanned: 1, repositories_failed: 0, findings: [finding],
    failures: ["Jira Bugs: Timeout"], hook_results: [], html_available: false, pdf_available: false,
    duration_seconds: 10, can_retry_publish: true, jira_results: [pending],
  };
  const linked = { ...pending, status: "existing" as const, jira_key: "TEST-10", jira_url: "https://test.atlassian.net/browse/TEST-10" };
  vi.spyOn(dashboardApi, "listScans").mockResolvedValue([run]);
  vi.spyOn(window, "confirm").mockReturnValue(true);
  const retry = vi.spyOn(dashboardApi, "retryScanPublish").mockResolvedValue({
    ...run, findings: [{ ...finding, jira_result: linked }], failures: [], state: "completed_with_findings",
    jira_results: [linked], can_retry_publish: false,
  });
  const container = document.createElement("div");
  const root = createRoot(container);
  try {
    await act(async () => root.render(<I18nProvider><AutoScanPage workspaceId="workspace-id" onError={vi.fn()} /></I18nProvider>));
    expect(container.querySelector(".scan-finding-meta")?.textContent).toContain("Unconfirmed");
    expect(container.querySelector("article details")?.textContent).toContain(finding.validation);
    const retryButton = [...container.querySelectorAll("button")].find((button) => button.textContent === "Retry Jira publish");
    await act(async () => retryButton!.click());
    expect(retry).toHaveBeenCalledExactlyOnceWith("workspace-id", "scan-1");
    expect(container.querySelector(".scan-finding-meta a")?.getAttribute("href")).toBe(linked.jira_url);
    expect(container.querySelector(".scan-finding-meta")?.textContent).toContain("Linked");
    expect(container.textContent).not.toContain("Retry Jira publish");
  } finally {
    await act(async () => root.unmount());
    vi.restoreAllMocks(); vi.unstubAllGlobals(); localStorage.clear();
  }
});
