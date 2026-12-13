import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { dashboardApi } from "../../app/api";
import { I18nProvider } from "../../shared/i18n";
import type { AutoTestCaseDetail, AutoTestRun, AutoTestRunDetail } from "../../shared/types";
import { AutoTestPage } from "./AutoTestPage";
import { AutoTestReport } from "./AutoTestReport";
import { messages } from "./autoTestLabels";

it("preserves the filter across tabs and only navigates between matching test cases", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  localStorage.setItem("lumon.locale", "en");
  const run: AutoTestRun = {
    run_id: "latest", issue_key: "QA-2", issue_title: "Submit survey", jira_site: "qa.atlassian.net",
    started_at: "2026-01-01T00:00:00Z", finished_at: "2026-01-01T00:01:00Z", status: "completed",
    phase: "finished", detail: "", attempt_count: 1, stopping: false, publishable: false,
    counts: { passed: 1, failed: 2 }, artifacts: [], jira: { status: "pending", detail: "", comment_id: null },
  };
  const example: AutoTestCaseDetail = {
    case_id: "TC-1", title: "Submit", primary_platform: "ios", platforms: ["ios"], targets: [["ios", "Survey"]],
    path: "Happy", ac_refs: ["AC-1"], preconditions: "", test_data: "", steps: [], expected: "Saved",
    status: "passed", detail: "", observations: [], artifacts: [],
  };
  vi.spyOn(dashboardApi, "autoTestSettings").mockResolvedValue({
    enabled: true, schedule_expression: "", jira_site: run.jira_site, jira_project: "QA",
    trigger_jql: "project = QA", qa_status: "QA", blocked_status: "Blocked",
  });
  vi.spyOn(dashboardApi, "autoTestHistory").mockResolvedValue({
    runs: [run], active_run: null, attempts: [run], poll: null, starting: false,
  });
  vi.spyOn(dashboardApi, "autoTestRun").mockResolvedValue({
    ...run, model_name: "", pilot: false, revisions: [], builds: {},
    cases: [
      example,
      { ...example, case_id: "TC-2", title: "Resubmit", status: "failed", detail: "Duplicate submission",
        observations: [{ platform: "ios", expected: "Reject duplicate", actual: "Saved twice", matched: false }] },
      { ...example, case_id: "TC-3", title: "Refresh", status: "failed", ac_refs: ["AC-2"],
        primary_platform: "android", platforms: ["android"], targets: [["android", "Survey"]],
        capability_checks: ["Check the submission count"] },
    ],
    criteria: [
      { id: "AC-1", quote: "A survey can be submitted once.", gap: "Check duplicates" },
      { id: "AC-2", quote: "A survey can be refreshed.", gap: null },
    ],
    gaps: ["Offline submission"],
  });
  const mount = document.createElement("div");
  document.body.append(mount);
  const root = createRoot(mount);
  try {
    await act(async () => root.render(<I18nProvider><AutoTestPage workspaceId="ws" onSettings={vi.fn()} onError={vi.fn()} /></I18nProvider>));
    await act(async () => mount.querySelector<HTMLButtonElement>(".auto-test-open")!.click());
    let tabs = mount.querySelectorAll<HTMLButtonElement>('[role="tab"]');
    const panel = () => mount.querySelector('[role="tabpanel"]:not([hidden])')!;
    const filter = mount.querySelector<HTMLSelectElement>('select[aria-label="Filter cases by status"]')!;
    expect(tabs).toHaveLength(3);
    expect(tabs[0].getAttribute("aria-controls")).toBe(panel().id);
    expect(mount.querySelector(".auto-test-summary")?.textContent?.match(/iOS · Survey/g)).toHaveLength(1);
    await act(async () => {
      filter.value = "failed";
      filter.dispatchEvent(new Event("change", { bubbles: true }));
    });
    expect(panel().textContent).toContain("TC-2");
    expect(panel().textContent).not.toContain("TC-1");
    expect(mount.querySelector(".auto-test-case-total strong")?.textContent).toBe("3");
    await act(async () => tabs[1].click());
    expect(panel().textContent).toContain("Check duplicates");
    expect(filter.isConnected).toBe(false);
    const linked = () => panel().querySelector<HTMLButtonElement>(".auto-test-linked-cases button")!;
    expect(linked().textContent).toContain("TC-1");
    await act(async () => linked().click());
    expect(mount.querySelector("#auto-test-case-title")?.textContent).toBe("Submit");
    await act(async () => mount.querySelector<HTMLButtonElement>(".auto-test-case-view .auto-test-back")!.click());
    expect(document.activeElement).toBe(linked());
    tabs = mount.querySelectorAll<HTMLButtonElement>('[role="tab"]');
    expect(tabs[1].getAttribute("aria-selected")).toBe("true");
    await act(async () => { tabs[1].dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowRight", bubbles: true })); });
    expect(document.activeElement).toBe(tabs[2]);
    expect(tabs[2].getAttribute("aria-selected")).toBe("true");
    expect(panel().textContent).toContain("Offline submission");
    await act(async () => { tabs[2].dispatchEvent(new KeyboardEvent("keydown", { key: "Home", bubbles: true })); });
    expect(document.activeElement).toBe(tabs[0]);
    expect(mount.querySelector<HTMLSelectElement>('select[aria-label="Filter cases by status"]')?.value).toBe("failed");
    const open = () => panel().querySelector<HTMLButtonElement>(".auto-test-case")!;
    await act(async () => open().click());
    const title = () => mount.querySelector("#auto-test-case-title")!;
    const previous = () => mount.querySelector<HTMLButtonElement>('button[aria-label="Previous case"]')!;
    const next = () => mount.querySelector<HTMLButtonElement>('button[aria-label="Next case"]')!;
    expect(document.activeElement).toBe(title());
    expect(title().textContent).toBe("Resubmit");
    expect(mount.querySelector(".auto-test-case-facts .lucide-ios")).not.toBeNull();
    expect(previous().disabled).toBe(true);
    expect(mount.querySelectorAll(".auto-test-case-index button")).toHaveLength(2);
    expect(mount.querySelector(".auto-test-case-criteria")?.textContent).toContain("Check duplicates");
    expect(mount.querySelector(".auto-test-case-criteria")?.textContent).not.toContain("AC-2");
    expect(mount.querySelector(".auto-test-message")?.textContent).toContain("Duplicate submission");
    expect(mount.querySelector(".auto-test-observations")?.textContent).toContain("Reject duplicate");
    expect(mount.querySelector(".auto-test-observations")?.textContent).toContain("Saved twice");
    expect(mount.querySelector(".auto-test-observations")?.textContent).toContain("Not matched");
    await act(async () => next().click());
    expect(title().textContent).toBe("Refresh");
    expect(mount.querySelector(".auto-test-case-facts .lucide-android")).not.toBeNull();
    expect(next().disabled).toBe(true);
    expect(mount.querySelector(".auto-test-case-index [aria-current]")?.textContent).toContain("TC-3");
    expect(mount.querySelector(".auto-test-case-criteria")?.textContent).not.toContain("AC-1");
    expect(mount.querySelector(".auto-test-case-steps")?.textContent).toContain("Check the submission count");
    expect(mount.querySelector(".auto-test-observations")).toBeNull();
    await act(async () => previous().click());
    expect(title().textContent).toBe("Resubmit");
    await act(async () => mount.querySelectorAll<HTMLButtonElement>(".auto-test-case-index button")[1].click());
    expect(title().textContent).toBe("Refresh");
    await act(async () => { title().dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })); });
    expect(document.activeElement).toBe(open());
    expect(mount.querySelector<HTMLSelectElement>('select[aria-label="Filter cases by status"]')?.value).toBe("failed");
    expect(panel().querySelectorAll(".auto-test-case")).toHaveLength(2);
    expect(dashboardApi.autoTestRun).toHaveBeenCalledTimes(1);
  } finally {
    await act(async () => root.unmount());
    mount.remove();
    localStorage.removeItem("lumon.locale");
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  }
});

it("distinguishes data setup, queued and unexecuted cases and keeps the original blocker available", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  const item: AutoTestCaseDetail = {
    case_id: "TC-001", title: "Expired survey", path: "Sad", primary_platform: "ios", platforms: ["ios"],
    ac_refs: ["AC-1"], preconditions: "", test_data: "", expected: "Closed", observations: [], steps: [],
    status: "not_run", detail: "Awaiting execution.", artifacts: [],
  };
  const live: AutoTestRunDetail = {
    run_id: "live", issue_key: "QA-1", issue_title: "Survey", jira_site: "example.test",
    started_at: "2026-01-01T00:00:00Z", finished_at: null, status: "running", phase: "preparing",
    current_case_id: item.case_id, total_steps: 2, counts: { not_run: 2 }, detail: "",
    attempt_count: 1, stopping: false, publishable: false, artifacts: [], model_name: "", pilot: false,
    jira: { status: "pending", detail: "", comment_id: null }, revisions: [], builds: {},
    cases: [item, { ...item, case_id: "TC-002", title: "Open survey" }],
    criteria: [{ id: "AC-1", quote: "Show an expiry notice", gap: null }],
    gaps: ["No stable locator", "Source reference only. Deployment revision not verified for app (TC-001)"],
  };
  const reason = "TC-001: Test data unavailable. No eligible survey.";
  const blocked: AutoTestRunDetail = {
    ...live, status: "blocked", phase: "finished", current_case_id: null, detail: reason,
    cases: [{ ...item, status: "blocked", detail: reason }, live.cases[1]], counts: { blocked: 1, not_run: 1 },
    gaps: [...live.gaps, "AC-1：Still unverified."],
  };
  const fetch = vi.spyOn(dashboardApi, "autoTestRun");
  const mount = document.createElement("div");
  document.body.append(mount);
  const root = createRoot(mount);
  const open = vi.fn();
  async function render(run: AutoTestRunDetail, caseId?: string) {
    fetch.mockResolvedValue(run);
    await act(async () => root.render(<I18nProvider><AutoTestReport run={run} workspaceId="ws" copy={messages["zh-TW"]}
      duration="1m" date={new Intl.DateTimeFormat("zh-TW")} pending={false} busy={false} perform={vi.fn()}
      caseId={caseId} onSelectCase={open} /></I18nProvider>));
  }
  try {
    await render(live);
    const current = mount.querySelector<HTMLButtonElement>("#auto-test-current-case")!;
    expect(current.textContent).toContain("Expired survey");
    expect(mount.querySelector(".auto-test-now")?.textContent).toContain("正在準備測試資料");
    expect(mount.querySelector(".auto-test-cases")?.textContent).toContain("異常流程");
    expect(mount.querySelector(".auto-test-outcomes")?.textContent).toContain("準備中1等待執行1");
    expect(mount.querySelector(".auto-test-outcomes")?.textContent).not.toContain("未執行");
    await act(async () => current.click());
    expect(open).toHaveBeenCalledWith("TC-001");
    await render({ ...live, phase: "testing", current_step: 1 });
    expect(mount.querySelector(".auto-test-now")?.textContent).toContain("步驟 1/2");
    await act(async () => mount.querySelector<HTMLButtonElement>("#auto-test-tab-gaps")!.click());
    expect(mount.querySelector(".auto-test-notes-intro")?.textContent).toContain("測試仍在進行");
    await render(blocked);
    expect(mount.querySelector(".auto-test-now")).toBeNull();
    expect(mount.querySelector(".auto-test-message strong")?.textContent).toBe("尚未取得可用的測試資料");
    expect(mount.querySelector(".auto-test-message details")?.hasAttribute("open")).toBe(false);
    expect(mount.querySelector(".auto-test-message pre")?.textContent).toBe(reason);
    expect(mount.querySelector(".auto-test-outcomes")?.textContent).toContain("阻塞1未執行1");
    expect(mount.querySelector(".auto-test-notes-list ul:not([hidden])")?.textContent).toBe("AC-1：Still unverified.");
    const toggle = mount.querySelector<HTMLButtonElement>(".auto-test-notes-intro button")!;
    await act(async () => toggle.click());
    expect(mount.querySelectorAll(".auto-test-notes-list ul:not([hidden])")).toHaveLength(3);
    expect(mount.querySelector("#auto-test-notes-sourceNotes")?.textContent).toContain("app (TC-001) · 尚未核對部署版本");
    await act(async () => toggle.click());
    expect(mount.querySelectorAll(".auto-test-notes-list ul:not([hidden])")).toHaveLength(0);
    const review: AutoTestRunDetail = {
      ...blocked, counts: { blocked: 1, review: 2 },
      cases: [
        blocked.cases[0],
        { ...live.cases[1], title: "TC-002 Open survey", status: "review", simulated: true, detail: "Isolated screen" },
        { ...item, case_id: "TC-003", title: "Visual check", status: "review", simulated: false },
      ],
    };
    await render(review);
    await act(async () => mount.querySelector<HTMLButtonElement>("#auto-test-tab-cases")!.click());
    const labels = Array.from(mount.querySelectorAll(".auto-test-cases .auto-test-case-status"), el => el.textContent);
    expect(labels).toEqual(["阻塞", "Mock · 待複核", "待複核"]);
    expect(mount.querySelector("#auto-test-open-case-TC-002 strong")?.textContent).toBe("Open survey");
    await render(review, "TC-002");
    expect(mount.querySelector("#auto-test-case-title")?.textContent).toBe("Open survey");
    expect(mount.querySelector(".auto-test-case-facts")?.textContent).toContain("Mock · 待複核");
    expect(mount.querySelector(".auto-test-message strong")?.textContent).toBe(messages["zh-TW"].mockScope);
    expect(mount.querySelector(".auto-test-message pre")?.textContent).toBe("Isolated screen");
  } finally {
    await act(async () => root.unmount());
    mount.remove();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  }
});

it("opens the running issue and switches between its saved attempts", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  localStorage.setItem("lumon.locale", "en");
  const run: AutoTestRun = {
    run_id: "run", issue_key: "QA-1", issue_title: "Draft", jira_site: "example.atlassian.net",
    started_at: "2026-01-01T00:05:00Z", finished_at: null, status: "running", phase: "claiming", detail: "Checking issue",
    attempt_count: 2,
    stopping: false, publishable: false, counts: {}, artifacts: [], has_log: true,
    jira: { status: "pending", detail: "", comment_id: null },
  };
  const older: AutoTestRun = {
    ...run, run_id: "previous", started_at: "2026-01-01T00:00:00Z", finished_at: "2026-01-01T00:00:22Z",
    status: "blocked", phase: "finished", detail: "The first build was unavailable.", attempt_count: 1,
  };
  const otherSite = { ...older, run_id: "other-site", jira_site: "other.atlassian.net", issue_title: "Another site" };
  const detail: AutoTestRunDetail = {
    ...run, model_name: "model", pilot: false,
    revisions: [{ repository: "app", branch: "main", sha: "1234567890" }],
    criteria: [{ id: "AC-1", quote: "A signed-in user can save a draft.", gap: null }],
    builds: { web: "build one" }, gaps: ["Missing evidence"], cases: [{
      case_id: "TC-001", title: "Save draft", path: "Happy", primary_platform: "web", platforms: ["web"],
      ac_refs: ["AC-1"], preconditions: "Signed in", test_data: "Synthetic user", expected: "Saved",
      steps: [{ platform: "web", action: "Click save" }], status: "passed", detail: "Confirmed",
      observations: [{ platform: "web", expected: "Saved", actual: "Saved", matched: true }],
      artifacts: [{ filename: "screen.png", kind: "screenshot", case_id: "TC-001", platform: "web", attempt: 1 }],
    }],
  };
  vi.spyOn(dashboardApi, "autoTestSettings").mockResolvedValue({
    enabled: true, schedule_expression: "", jira_site: "example.atlassian.net", jira_project: "QA",
    trigger_jql: "test", qa_status: "QA Verification", blocked_status: "Waiting for QA Input",
  });
  const history = vi.spyOn(dashboardApi, "autoTestHistory").mockImplementation(async (_workspace, issueRunId) => ({
    runs: [run, otherSite], active_run: run, attempts: issueRunId === run.run_id ? [run, older] : [],
    poll: null, starting: false,
  }));
  vi.spyOn(dashboardApi, "autoTestRun").mockImplementation(async (_workspace, runId) => runId === older.run_id
    ? { ...detail, ...older, criteria: [], cases: [], revisions: [], gaps: [], builds: {} } : detail);
  const log = vi.spyOn(dashboardApi, "autoTestLog").mockResolvedValue("Fixture log: opening Chromium");
  const stop = vi.spyOn(dashboardApi, "stopAutoTest").mockResolvedValue({ accepted: true });
  vi.spyOn(dashboardApi, "autoTestWorkflow").mockResolvedValue({ source: "@startuml\nA -> B: Test\n@enduml", revision: "r", saved: false });
  vi.spyOn(dashboardApi, "validateAutoTestWorkflow").mockResolvedValue();
  const mount = document.createElement("div");
  document.body.append(mount);
  const root = createRoot(mount);
  try {
    await act(async () => root.render(<I18nProvider><AutoTestPage workspaceId="ws" onSettings={vi.fn()} onError={vi.fn()} /></I18nProvider>));
    const runningCard = mount.querySelector(".auto-test-running")!;
    expect(runningCard.querySelector('[aria-current="step"]')?.textContent).toBe("Claiming Jira card");
    expect(runningCard.querySelector(".auto-test-stages")?.textContent).toContain("Preparing data");
    expect(mount.querySelectorAll(".auto-test-history tbody tr")).toHaveLength(2);
    expect(mount.querySelector(".auto-test-open")?.textContent).toContain("2 runs");
    expect(mount.querySelector(".auto-test-open")?.textContent).toContain("example.atlassian.net");
    await act(async () => runningCard.querySelector<HTMLButtonElement>(".panel-heading button")!.click());
    expect(stop).toHaveBeenCalledWith("ws", run.run_id);
    await act(async () => mount.querySelector<HTMLButtonElement>("#auto-test-running-open")!.click());
    expect(history).toHaveBeenLastCalledWith("ws", run.run_id);
    const historyToggle = mount.querySelector<HTMLButtonElement>('[aria-controls="auto-test-attempts"]')!;
    expect(historyToggle.getAttribute("aria-expanded")).toBe("false");
    expect(mount.querySelectorAll(".auto-test-attempt-open")).toHaveLength(2);
    const caseRow = mount.querySelector<HTMLButtonElement>(".auto-test-case")!;
    expect(mount.querySelector("#auto-test-case-title")).toBeNull();
    expect(mount.querySelector(".auto-test-case-total strong")?.textContent).toBe("1");
    expect(mount.querySelector(".auto-test-outcomes .is-passed dd")?.textContent).toBe("1");
    expect(mount.textContent).toContain("app@main (12345678)");
    expect(mount.textContent).toContain("Missing evidence");
    await act(async () => Array.from(mount.querySelectorAll("button")).find(button => button.textContent === "Run log")!.click());
    expect(log).toHaveBeenCalledWith("ws", run.run_id, expect.any(AbortSignal));
    expect(mount.querySelector(".auto-test-log")?.textContent).toBe("Fixture log: opening Chromium");
    await act(async () => caseRow.click());
    expect(mount.querySelector("#auto-test-case-title")?.textContent).toBe("Save draft");
    expect(mount.querySelector(".auto-test-case-pager")).toBeNull();
    expect(mount.querySelector(".auto-test-observations")?.textContent).toContain("Matched");
    expect(mount.textContent).toContain("Synthetic user");
    expect(mount.textContent).toContain("A signed-in user can save a draft.");
    expect(mount.textContent).toContain("Click save");
    await act(async () => mount.querySelector<HTMLButtonElement>(".auto-test-file-preview")!.click());
    expect(mount.querySelector('dialog img')?.getAttribute("src")).toContain("screen.png?inline=true");
    await act(async () => mount.querySelector<HTMLButtonElement>('dialog button[aria-label="Close"]')!.click());
    expect(mount.querySelector("#auto-test-case-title")?.textContent).toBe("Save draft");
    await act(async () => mount.querySelector<HTMLButtonElement>(".auto-test-case-view .auto-test-back")!.click());
    expect(document.activeElement).toBe(mount.querySelector(".auto-test-case"));
    await act(async () => historyToggle.click());
    expect(historyToggle.getAttribute("aria-expanded")).toBe("true");
    await act(async () => mount.querySelectorAll<HTMLButtonElement>(".auto-test-attempt-open")[1].click());
    expect(historyToggle.getAttribute("aria-expanded")).toBe("false");
    expect(document.activeElement).toBe(historyToggle);
    expect(mount.querySelectorAll(".auto-test-message")).toHaveLength(1);
    expect(mount.textContent).toContain("The first build was unavailable.");
    expect(mount.querySelector(".auto-test-outcomes")).toBeNull();
    expect(mount.querySelector('[role="tablist"]')).toBeNull();
    expect(Array.from(mount.querySelectorAll("button")).find(item => item.textContent === "Reset")?.disabled).toBe(true);
    expect(mount.textContent).toContain("22s");
    expect(mount.textContent).not.toContain("Checking issue");
    expect(mount.textContent).not.toContain("Click save");
    expect(mount.querySelectorAll(".auto-test-attempt-open")[1].getAttribute("aria-current")).toBe("true");
    await act(async () => mount.querySelector<HTMLButtonElement>(".auto-test-back")!.click());
    expect(document.activeElement?.id).toBe("auto-test-running-open");
    await act(async () => Array.from(mount.querySelectorAll("button")).find((button) => button.textContent === "Workflow")!.click());
    expect(mount.querySelector("dialog")?.textContent).toContain("Auto Test workflow");
  } finally {
    await act(async () => root.unmount());
    mount.remove();
    localStorage.removeItem("lumon.locale");
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  }
});

it("checks the environment and pilots only a valid issue without a trigger query", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  localStorage.setItem("lumon.locale", "en");
  vi.spyOn(dashboardApi, "autoTestSettings").mockResolvedValue({
    enabled: false, schedule_expression: "*/5 * * * *", jira_site: "qa.atlassian.net", jira_project: "QA", trigger_jql: "",
    qa_status: "IN QA", blocked_status: "Block",
  });
  vi.spyOn(dashboardApi, "autoTestHistory").mockResolvedValue({ runs: [], active_run: null, attempts: [], poll: null, starting: false });
  const pilot = vi.spyOn(dashboardApi, "startAutoTest").mockResolvedValue({ accepted: true });
  const check = vi.spyOn(dashboardApi, "autoTestPreflight").mockResolvedValue({
    ready: false, checks: [
      { name: "Playwright Chromium", status: "ready", detail: "Local Chromium started." },
      { name: "iOS", status: "blocked", detail: "Set up Codex Computer Use on the Auto Test worker." },
    ],
    qa_variables: { LUMON_QA_USER: true, LUMON_QA_PASSWORD: false },
  });
  const mount = document.createElement("div");
  document.body.append(mount);
  const root = createRoot(mount);
  const button = (label: string) => Array.from(mount.querySelectorAll("button")).find(item => item.textContent === label)!;
  async function enter(input: HTMLInputElement, value: string): Promise<void> {
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, value);
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
  }
  try {
    await act(async () => root.render(<I18nProvider><AutoTestPage workspaceId="ws" onSettings={vi.fn()} onError={vi.fn()} /></I18nProvider>));
    expect(mount.querySelector(".auto-test-running")).toBeNull();
    expect(mount.textContent).toContain("Schedule off");
    expect(button("Run now").disabled).toBe(true);
    await act(async () => button("Check environment").click());
    expect(check).toHaveBeenCalledWith("ws");
    expect(mount.textContent).toContain("Local Chromium started.");
    expect(mount.textContent).toContain("Set up Codex Computer Use on the Auto Test worker.");
    expect(mount.textContent).toContain("LUMON_QA_PASSWORDMissing");
    await act(async () => mount.querySelector<HTMLButtonElement>('.auto-test-diagnostics [aria-label="Close"]')!.click());
    expect(mount.querySelector(".auto-test-diagnostics")).toBeNull();
    expect(document.activeElement).toBe(button("Check environment"));
    const input = mount.querySelector("input")!;
    await enter(input, "OTHER-8");
    expect(button("Run pilot").disabled).toBe(true);
    await enter(input, "  qa-8  ");
    expect(button("Run pilot").disabled).toBe(false);
    await act(async () => button("Run pilot").click());
    expect(pilot).toHaveBeenCalledWith("ws", undefined, "QA-8");
  } finally {
    await act(async () => root.unmount());
    mount.remove();
    localStorage.removeItem("lumon.locale");
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  }
});

it("keeps the status filter and shows a shared blocker once without hiding other case errors", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  localStorage.setItem("lumon.locale", "en");
  const run: AutoTestRun = {
    run_id: "ios", issue_key: "QA-5", issue_title: "Open survey", jira_site: "qa.atlassian.net",
    started_at: "2026-01-01T00:00:00Z", finished_at: "2026-01-01T00:01:15Z", status: "blocked",
    phase: "finished", detail: "Build failed\nMissing dependency", attempt_count: 1, stopping: false,
    publishable: false, counts: { blocked: 3 }, artifacts: [], jira: { status: "pending", detail: "", comment_id: null },
  };
  vi.spyOn(dashboardApi, "autoTestSettings").mockResolvedValue({
    enabled: true, schedule_expression: "*/5 * * * *", jira_site: run.jira_site, jira_project: "QA", trigger_jql: "test",
    qa_status: "QA", blocked_status: "Block",
  });
  vi.spyOn(dashboardApi, "autoTestHistory").mockResolvedValue({
    runs: [run, { ...run, issue_key: "QA-6", run_id: "web", status: "completed", issue_title: "Another issue" }],
    active_run: null, attempts: [], poll: null, starting: false,
  });
  vi.spyOn(dashboardApi, "autoTestRun").mockResolvedValue({
    ...run, model_name: "", pilot: false, revisions: [], criteria: [], builds: {}, gaps: [],
    cases: [run.detail, run.detail, "No test account"].map((detail, index) => ({
      case_id: "TC-" + index, title: "Open a survey", path: "Regression", primary_platform: "ios",
      platforms: ["ios"], ac_refs: [], preconditions: "", test_data: "", expected: "Closed",
      steps: [], status: "blocked", detail, observations: [], artifacts: [],
    })),
  });
  const onSettings = vi.fn();
  const mount = document.createElement("div");
  document.body.append(mount);
  const root = createRoot(mount);
  const filter = () => mount.querySelector<HTMLSelectElement>("#auto-test-filter")!;
  async function selectStatus(value: string): Promise<void> {
    await act(async () => {
      filter().value = value;
      filter().dispatchEvent(new Event("change", { bubbles: true }));
    });
  }
  try {
    await act(async () => root.render(<I18nProvider><AutoTestPage workspaceId="ws" onSettings={onSettings} onError={vi.fn()} /></I18nProvider>));
    expect(mount.textContent).toContain("Every 5 minutes");
    await selectStatus("running");
    expect(mount.textContent).toContain("No matching test runs");
    await selectStatus("blocked");
    expect(mount.querySelectorAll(".auto-test-open")).toHaveLength(1);
    expect(mount.querySelector(".auto-test-table-duration span")?.textContent).toBe("1m 15s");
    await act(async () => mount.querySelector<HTMLButtonElement>(".auto-test-open")!.click());
    expect(mount.querySelectorAll(".auto-test-case")).toHaveLength(3);
    expect(mount.querySelector(".auto-test-summary")?.textContent).toContain("iOS");
    expect(mount.querySelector(".auto-test-outcomes .is-blocked dd")?.textContent).toBe("3");
    expect(mount.querySelector(".auto-test-report select")).toBeNull();
    expect(mount.querySelector(".auto-test-panels h2")?.textContent).toContain("Test cases");
    expect(mount.querySelector(".auto-test-message summary")?.textContent).toBe("Build failed");
    expect(mount.textContent?.match(/Missing dependency/g)).toHaveLength(1);
    await act(async () => mount.querySelector<HTMLButtonElement>(".auto-test-case")!.click());
    expect(mount.querySelector(".auto-test-message summary")?.textContent).toBe("Build failed");
    expect(mount.textContent?.match(/Missing dependency/g)).toHaveLength(1);
    expect(mount.querySelector(".auto-test-observations")).toBeNull();
    await act(async () => mount.querySelectorAll<HTMLButtonElement>(".auto-test-case-index button")[2].click());
    expect(mount.querySelector(".auto-test-message")?.textContent).toBe("No test account");
    expect(mount.textContent).not.toContain("Missing dependency");
    await act(async () => mount.querySelector<HTMLButtonElement>(".auto-test-case-view .auto-test-back")!.click());
    await act(async () => mount.querySelector<HTMLButtonElement>(".auto-test-toolbar .button-secondary")!.click());
    expect(onSettings).toHaveBeenCalledOnce();
    await act(async () => mount.querySelector<HTMLButtonElement>(".auto-test-back")!.click());
    expect(filter().value).toBe("blocked");
    expect(document.activeElement).toBe(mount.querySelector(".auto-test-open"));
  } finally {
    await act(async () => root.unmount());
    mount.remove();
    localStorage.removeItem("lumon.locale");
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  }
});

it("confirms a card reset, keeps failed attempts visible, then offers a fresh pilot by key", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  localStorage.setItem("lumon.locale", "en");
  const run: AutoTestRun = {
    run_id: "latest", issue_key: "QA-1", issue_title: "Save draft", jira_site: "qa.atlassian.net",
    started_at: "2026-01-01T00:00:00Z", finished_at: "2026-01-01T00:01:15Z", status: "blocked",
    phase: "finished", detail: "Build failed", attempt_count: 2, stopping: false,
    publishable: false, counts: {}, artifacts: [], jira: { status: "pending", detail: "", comment_id: null },
  };
  let archived = false;
  vi.spyOn(dashboardApi, "autoTestSettings").mockResolvedValue({
    enabled: false, schedule_expression: "", jira_site: run.jira_site, jira_project: "QA",
    trigger_jql: "", qa_status: "QA", blocked_status: "Block",
  });
  vi.spyOn(dashboardApi, "autoTestHistory").mockImplementation(async (_, issueRunId) => ({
    runs: archived ? [] : [run], attempts: issueRunId ? [run, { ...run, run_id: "older" }] : [],
    active_run: null, poll: null, starting: false,
  }));
  vi.spyOn(dashboardApi, "autoTestRun").mockResolvedValue({
    ...run, model_name: "", pilot: false, revisions: [], criteria: [], builds: {}, gaps: [], cases: [],
  });
  const confirm = vi.spyOn(window, "confirm").mockReturnValueOnce(false).mockReturnValue(true);
  const reset = vi.spyOn(dashboardApi, "resetAutoTestCard").mockRejectedValueOnce(new Error("Busy"))
    .mockImplementation(async () => { archived = true; });
  const pilot = vi.spyOn(dashboardApi, "startAutoTest").mockResolvedValue({ accepted: true });
  const onError = vi.fn();
  const mount = document.createElement("div");
  document.body.append(mount);
  const root = createRoot(mount);
  const button = (label: string) => Array.from(mount.querySelectorAll("button")).find(item => item.textContent === label)!;
  try {
    await act(async () => root.render(<I18nProvider><AutoTestPage workspaceId="ws" onSettings={vi.fn()} onError={onError} /></I18nProvider>));
    await act(async () => mount.querySelector<HTMLButtonElement>(".auto-test-open")!.click());
    await act(async () => button("Reset").click());
    expect(confirm).toHaveBeenCalledWith(expect.stringContaining("QA-1"));
    expect(reset).not.toHaveBeenCalled();
    await act(async () => button("Reset").click());
    expect(onError).toHaveBeenLastCalledWith(expect.any(String));
    expect(mount.querySelectorAll(".auto-test-attempt-open")).toHaveLength(2);
    await act(async () => button("Reset").click());
    expect(reset).toHaveBeenLastCalledWith("ws", "latest", ["latest", "older"]);
    expect(mount.querySelector(".auto-test-open")).toBeNull();
    expect(mount.querySelector(".auto-test-reset-done")?.textContent).toContain("QA-1");
    const input = mount.querySelector<HTMLInputElement>("#auto-test-pilot-key")!;
    expect(input.value).toBe("QA-1");
    expect(document.activeElement).toBe(input);
    expect(pilot).not.toHaveBeenCalled();
    await act(async () => button("Run pilot").click());
    expect(pilot).toHaveBeenCalledWith("ws", undefined, "QA-1");
    expect(mount.querySelector(".auto-test-reset-done")).toBeNull();
  } finally {
    await act(async () => root.unmount());
    mount.remove();
    localStorage.removeItem("lumon.locale");
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  }
});
