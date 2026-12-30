import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { dashboardApi } from "../../app/api";
import { I18nProvider } from "../../shared/i18n";
import type { AutoTestCaseDetail, AutoTestRun, AutoTestRunDetail } from "../../shared/types";
import { AutoTestPage } from "./AutoTestPage";
import { AutoTestReport } from "./AutoTestReport";
import { messages } from "./autoTestLabels";
import { RunStages, runDuration } from "./RunStages";

async function caseDiagnostics(mount: HTMLElement, open: boolean): Promise<void> {
  const target = open ? ".auto-test-diagnostics > button" : ".auto-test-drawer button";
  await act(async () => mount.querySelector<HTMLButtonElement>(".auto-test-case-view " + target)!.click());
  expect(mount.querySelector(".auto-test-case-view[open]")).not.toBeNull();
}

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
        observations: [{ platform: "ios", target: "Survey", expected: "Reject duplicate", actual: "Saved twice", matched: false }] },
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
    const filter = mount.querySelector<HTMLButtonElement>('.auto-test-outcomes .is-failed')!;
    expect(filter.textContent).toBe("2 Failed");
    expect(filter.getAttribute("aria-pressed")).toBe("false");
    expect(tabs).toHaveLength(3);
    expect(tabs[0].getAttribute("aria-controls")).toBe(panel().id);
    expect(mount.querySelector(".auto-test-summary")?.textContent?.match(/iOS · Survey/g)).toHaveLength(1);
    await act(async () => filter.click());
    expect(filter.getAttribute("aria-pressed")).toBe("true");
    expect(panel().textContent).toContain("TC-2");
    expect(panel().textContent).not.toContain("TC-1");
    expect(tabs[0].querySelector(".auto-test-count")?.textContent).toBe("2");
    expect(mount.querySelector(".auto-test-title-line .is-review:disabled")?.textContent).toBe("0 Needs manual review");
    await act(async () => tabs[1].click());
    expect(panel().textContent).toContain("Check duplicates");
    expect(mount.querySelector(".auto-test-outcomes")?.closest("[hidden]")).toBeNull();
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
    expect(filter.getAttribute("aria-pressed")).toBe("true");
    const open = () => panel().querySelector<HTMLButtonElement>(".auto-test-case")!;
    await act(async () => open().click());
    const title = () => mount.querySelector("#auto-test-case-title")!;
    const previous = () => mount.querySelector<HTMLButtonElement>('button[aria-label="Previous case"]')!;
    const next = () => mount.querySelector<HTMLButtonElement>('button[aria-label="Next case"]')!;
    expect(document.activeElement).toBe(title());
    expect(title().textContent).toBe("Resubmit");
    expect(mount.querySelector(".auto-test-case-facts .lucide-ios")).not.toBeNull();
    expect(previous().disabled).toBe(true);
    expect(mount.querySelectorAll(".auto-test-case-pager option")).toHaveLength(2);
    expect(mount.querySelector("dialog.auto-test-case-view[open]")).not.toBeNull();
    expect(mount.querySelector(".auto-test-case-outcome")?.textContent).toContain("ExpectedFailedSaved");
    expect(mount.querySelector(".auto-test-case-observed")?.textContent).toContain("Saved twice");
    const criteria = mount.querySelector(".auto-test-case-criteria")!;
    expect(criteria.querySelector("h2")?.textContent).toBe(messages.en.criteria);
    expect(mount.querySelector(".auto-test-case-info details")).toBeNull();
    expect(criteria.textContent).toContain("Check duplicates");
    expect(mount.querySelector(".auto-test-case-criteria")?.textContent).not.toContain("AC-2");
    await caseDiagnostics(mount, true);
    const observed = mount.querySelector(".auto-test-observations")!;
    expect(observed.textContent).toContain("Survey");
    expect(observed.textContent).toContain("Reject duplicate");
    expect(observed.textContent).toContain("Saved twice");
    expect(observed.textContent).toContain("Not matched");
    await caseDiagnostics(mount, false);
    await act(async () => next().click());
    expect(title().textContent).toBe("Refresh");
    expect(mount.querySelector(".auto-test-case-facts .lucide-android")).not.toBeNull();
    expect(next().disabled).toBe(true);
    expect(mount.querySelector(".auto-test-case-info details")).toBeNull();
    expect(mount.querySelector<HTMLSelectElement>(".auto-test-case-pager select")?.value).toBe("TC-3");
    expect(mount.querySelector(".auto-test-case-criteria")?.textContent).not.toContain("AC-1");
    await caseDiagnostics(mount, true);
    expect(mount.querySelector(".auto-test-drawer")?.textContent).toContain("Check the submission count");
    await caseDiagnostics(mount, false);
    expect(mount.querySelector(".auto-test-observations")).toBeNull();
    await act(async () => previous().click());
    expect(title().textContent).toBe("Resubmit");
    await act(async () => { title().dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowRight", bubbles: true })); });
    expect(title().textContent).toBe("Refresh");
    await act(async () => { title().dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })); });
    expect(document.activeElement).toBe(open());
    expect(mount.querySelector(".auto-test-outcomes .is-failed[aria-pressed=true]")).not.toBeNull();
    expect(panel().querySelectorAll(".auto-test-case")).toHaveLength(2);
    await act(async () => filter.click());
    expect(panel().querySelectorAll(".auto-test-case")).toHaveLength(3);
    expect(dashboardApi.autoTestRun).toHaveBeenCalledTimes(1);
  } finally {
    await act(async () => root.unmount());
    mount.remove();
    localStorage.removeItem("lumon.locale");
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  }
});

it.each([true, false])("keeps manual tests separate from answers and automatic verdicts (questions: %s)", async withQuestions => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  localStorage.setItem("lumon.locale", "en");
  const run: AutoTestRunDetail = {
    run_id: "manual", issue_key: "QA-2", issue_title: "Submit survey", jira_site: "qa.atlassian.net",
    started_at: "2026-01-01T00:00:00Z", finished_at: "2026-01-01T00:01:00Z", status: "completed",
    phase: "finished", detail: "", attempt_count: 1, stopping: false, publishable: true,
    model_name: "", pilot: false, revisions: [], builds: {}, gaps: [], artifacts: [],
    jira: { status: "published", detail: "", comment_id: "100", publication_version: 2,
      question_comment_id: withQuestions ? "101" : null },
    pending_questions: withQuestions ? ["Which test draft?"] : [],
    counts: withQuestions ? { passed: 1 } : {},
    cases: withQuestions ? [{
      case_id: "TC-001", title: "Preview survey", path: "Happy", primary_platform: "web", platforms: ["web"],
      status: "passed", expected: "Preview", test_data: "", preconditions: "", ac_refs: ["AC-1"],
      steps: [], detail: "", observations: [], artifacts: [],
    }] : [],
    criteria: [{ id: "AC-1", quote: "The participant receives a copy.", gap: null }],
    manual_count: 2, manual_checks: [{
      case_id: "MT-001", title: "Verify delivery", ac_refs: ["AC-1"], primary_platform: "web", target: "Portal",
      environment: "Staging", reason: "Needs a test device", preconditions: ["Sign in"], test_data: ["Draft 17"],
      steps: [{ action: "Submit draft", expected: "Submission accepted" },
        { action: "Open inbox", expected: "One copy", platform: "ios", target: "Mail" }],
    }, { ac_refs: ["AC-1"], action: "Check inbox", expected: "No duplicates" }],
  };
  vi.spyOn(dashboardApi, "autoTestSettings").mockResolvedValue({
    enabled: true, schedule_expression: "", jira_site: run.jira_site, jira_project: "QA",
    trigger_jql: "project = QA", qa_status: "QA", blocked_status: "Blocked",
  });
  vi.spyOn(dashboardApi, "autoTestHistory").mockResolvedValue({
    runs: [run], active_run: null, attempts: [run], poll: null, starting: false,
  });
  vi.spyOn(dashboardApi, "autoTestRun").mockResolvedValue(run);
  const mount = document.createElement("div");
  document.body.append(mount);
  const root = createRoot(mount);
  const click = async (selector: string) => act(async () => mount.querySelector<HTMLButtonElement>(selector)!.click());
  try {
    await act(async () => root.render(<I18nProvider><AutoTestPage workspaceId="ws" onSettings={vi.fn()} onError={vi.fn()} /></I18nProvider>));
    expect(mount.querySelector(".auto-test-result-summary .is-manual")?.textContent).toBe("2 Manual tests");
    expect(mount.querySelector(".auto-test-history .status-pill")?.textContent)
      .toBe(withQuestions ? messages.en.awaitingReply : messages.en.pendingManual);
    await click(".auto-test-open");
    expect(mount.querySelector(".auto-test-questions + a")?.getAttribute("href"))
      .toBe(withQuestions ? "https://qa.atlassian.net/browse/QA-2?focusedCommentId=101" : undefined);
    expect(mount.querySelector(".auto-test-outcomes .is-passed")?.textContent).toBe(withQuestions ? "1 Passed" : undefined);
    expect(mount.querySelector("#auto-test-tab-cases")?.textContent).toBe(withQuestions ? "Automated tests1" : undefined);
    expect(mount.querySelector(".auto-test-outcomes .is-review")?.textContent).toBe(withQuestions ? "0 Review" : undefined);
    await click(".auto-test-outcomes .is-manual");
    expect(mount.querySelector("#auto-test-tab-manual_checks")?.getAttribute("aria-selected")).toBe("true");
    await click("#auto-test-open-case-MT-001");
    const drawer = () => mount.querySelector(".auto-test-case-view")!;
    for (const text of ["Staging", "Needs a test device", "Sign in", "Draft 17", "Submission accepted", "iOS · Mail",
      "One copy", "AC-1", "The participant receives a copy."]) {
      expect(drawer().textContent).toContain(text);
    }
    expect(drawer().textContent).not.toMatch(/Evidence to collect|After testing/);
    expect(drawer().querySelector(".auto-test-case-observed")).toBeNull();
    await click('button[aria-label="Next case"]');
    expect(drawer().textContent).toContain("No duplicates");
    await click(".auto-test-case-pager .auto-test-back");
    expect(document.activeElement?.id).toBe("auto-test-open-case-MT-001");
    await click("#auto-test-tab-criteria");
    expect(mount.querySelectorAll(".auto-test-linked-cases button")).toHaveLength(withQuestions ? 3 : 2);
    await click("#auto-test-criterion-0-MT-001");
    expect(drawer().querySelector("h1")?.textContent).toBe("Verify delivery");
  } finally {
    await act(async () => root.unmount());
    mount.remove();
    localStorage.removeItem("lumon.locale");
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  }
});

it("follows the active step group and preserves distinct result sources after the run", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  const item: AutoTestCaseDetail = {
    case_id: "TC-001", title: "Confirm", path: "Happy", primary_platform: "ios",
    platforms: ["ios", "web"], targets: [["ios", "App"], ["web", "Portal"]],
    ac_refs: [], preconditions: "", test_data: "", expected: "Confirmed", observations: [],
    steps: [
      { platform: "ios", target: "App", action: "Open" },
      { platform: "ios", target: "App", action: "Confirm" },
      { platform: "web", target: "Portal", action: "Verify" },
    ],
    status: "not_run", detail: "", artifacts: [],
  };
  const live: AutoTestRunDetail = {
    run_id: "live", issue_key: "QA-1", issue_title: "Confirm", jira_site: "example.test",
    started_at: "2026-01-01T00:00:00Z", finished_at: null, status: "running", phase: "testing",
    current_case_id: item.case_id, total_steps: 3, current_step: 1, counts: { not_run: 1 }, detail: "",
    attempt_count: 1, stopping: false, publishable: false, artifacts: [], model_name: "", pilot: false,
    jira: { status: "pending", detail: "", comment_id: null }, revisions: [], builds: {},
    cases: [item], criteria: [], gaps: [],
  };
  const fetch = vi.spyOn(dashboardApi, "autoTestRun");
  const mount = document.createElement("div");
  const root = createRoot(mount);
  async function render(run: AutoTestRunDetail): Promise<void> {
    fetch.mockResolvedValue(run);
    await act(async () => root.render(<I18nProvider>
      <AutoTestReport run={run} workspaceId="ws" copy={messages.en} now={Date.parse("2026-01-01T00:01:00Z")} date={new Intl.DateTimeFormat("en")}
        pending={false} busy={false} perform={vi.fn()} caseId={item.case_id} onSelectCase={vi.fn()} />
    </I18nProvider>));
  }
  try {
    await render(live);
    expect(mount.querySelector(".auto-test-now")?.textContent).toContain("1–2/3");
    expect(mount.querySelectorAll(".auto-test-case-steps li.is-active")).toHaveLength(2);
    expect(mount.querySelector(".auto-test-observations")).toBeNull();
    await render({ ...live, current_step: 3 });
    expect(mount.querySelector(".auto-test-case-steps li.is-active")?.textContent).toContain("Verify");
    await render({ ...live, current_step: 3, stopping: true });
    expect(mount.querySelector(".auto-test-now")?.textContent).toBe("Stopping");
    expect(mount.querySelector(".auto-test-case-steps li.is-active")).toBeNull();
    await render({ ...live, status: "completed", counts: { failed: 1 }, cases: [
      { ...item, status: "failed", observations: [
        { platform: "ios", target: "App", expected: "", actual: "Saved", matched: true },
        { platform: "web", target: "Portal", expected: "", actual: "Missing", matched: false },
      ] },
    ] });
    expect(mount.querySelector(".auto-test-case-steps li.is-active")).toBeNull();
    await caseDiagnostics(mount, true);
    expect(mount.querySelector(".auto-test-observations")?.textContent).toContain("App");
    expect(mount.querySelector(".auto-test-observations")?.textContent).toContain("Portal");
    expect(mount.querySelector(".is-unmatched")?.textContent).toBe("Not matched");
    await caseDiagnostics(mount, false);
    const actual = "The saved subject is visible.\nThe original submission is missing.";
    const pending = {
      ...item, preconditions: "—", test_data: "An approved message", capability_checks: ["Read the record"], ac_refs: ["AC-1"],
      observations: [{ platform: "web" as const, target: "Portal", expected: "", actual, matched: false }],
      artifacts: [{ kind: "screenshot" as const, case_id: item.case_id, platform: "web" as const, target: "Portal",
        filename: "screen.png", purpose: "diagnostic" as const, step: 3, attempt: 2 }],
    };
    for (const status of ["review", "blocked", "not_run"] as const) {
      await render({ ...live, status: "completed", counts: { [status]: 1 },
        criteria: [{ id: "AC-1", quote: "Check the subject", gap: null }], cases: [{ ...pending, status }],
      });
      await caseDiagnostics(mount, true);
      expect(mount.querySelector(".auto-test-observations")?.textContent).toContain(actual);
      expect(mount.querySelector(".is-unmatched, .is-matched")).toBeNull();
      expect(mount.querySelector(".auto-test-case-data p")?.textContent).toBe("An approved message");
      expect(mount.querySelector(".auto-test-case-info details")).toBeNull();
      expect(mount.querySelector(".auto-test-case-criteria dd")?.textContent).toBe("Check the subject");
      expect(mount.querySelector(".auto-test-case-info")?.textContent).toContain("Read the record");
      expect(mount.querySelector(".auto-test-case-info")?.textContent).not.toContain("Preconditions");
      await caseDiagnostics(mount, false);
      expect(mount.querySelector(".auto-test-case-steps li:last-child .auto-test-thumbnail")?.textContent)
        .toBe("Preview screenshot · Web · Portal · Step 3 · #2 · Diagnostic only");
    }
  } finally {
    await act(async () => root.unmount());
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
      now={Date.parse("2026-01-01T00:01:00Z")} date={new Intl.DateTimeFormat("zh-TW")} pending={false} busy={false} perform={vi.fn()}
      caseId={caseId} onSelectCase={open} /></I18nProvider>));
  }
  try {
    await render(live);
    const current = mount.querySelector<HTMLButtonElement>("#auto-test-current-case")!;
    expect(current.textContent).toContain("Expired survey");
    expect(mount.querySelector(".auto-test-now")?.textContent).toContain("準備測試環境");
    expect(mount.querySelector(".auto-test-cases")?.textContent).toContain("異常流程");
    expect(mount.querySelector(".auto-test-outcomes")?.textContent).toContain("1 準備中1 等待執行");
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
    expect(mount.textContent).not.toContain(reason);
    const diagnostics = mount.querySelector<HTMLButtonElement>(".auto-test-diagnostics button")!;
    diagnostics.focus();
    await act(async () => diagnostics.click());
    expect(mount.querySelector("dialog pre")?.textContent).toBe(reason);
    await act(async () => mount.querySelector<HTMLButtonElement>("dialog button")!.click());
    expect(document.activeElement).toBe(diagnostics);
    expect(mount.querySelector(".auto-test-outcomes")?.textContent).toContain("1 阻塞1 未執行");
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
    expect(mount.querySelector(".auto-test-case-outcome")?.textContent).toContain("Mock · 需手工複核");
    expect(mount.querySelector(".auto-test-case-view .auto-test-message strong")?.textContent).toBe(messages["zh-TW"].mockScope);
    expect(mount.textContent).not.toContain("Isolated screen");
    const deployment = "Set a version probe for orders in staging in the workspace configuration.";
    const mixed: AutoTestRunDetail = {
      ...blocked, run_id: "blocked-example", pending_questions: ["可用的測試訂單編號？"],
      jira: { ...blocked.jira, comment_id: "123" }, counts: { blocked: 4 },
      cases: [blocked.cases[0], ...["TC-002", "TC-003"].map(case_id => ({
        ...item, case_id, status: "blocked" as const, detail: deployment,
      })), { ...item, case_id: "TC-004", status: "blocked", detail: "Mock login blocked." }],
    };
    await render(mixed);
    const groups = mount.querySelectorAll(".auto-test-blockers .auto-test-message");
    expect(groups).toHaveLength(3);
    expect(groups[1].textContent).toContain("無法確認部署版本 · orders · staging");
    expect(groups[1].textContent).toContain("無須先確認部署版本");
    expect(groups[2].textContent).toContain("Mock 測試無法登入");
    expect(mount.querySelector(".auto-test-questions")?.textContent).toContain("測試訂單編號");
    await act(async () => mount.querySelector<HTMLButtonElement>("#auto-test-blocked-TC-003")!.click());
    expect(open.mock.lastCall?.[0]).toBe("TC-003");
    await render(mixed, "TC-002");
    expect(mount.querySelector(".auto-test-case-view .auto-test-message")?.textContent).toContain("無須先確認部署版本");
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
      artifacts: [
        { filename: "legacy.png", kind: "screenshot", case_id: "TC-001", platform: "web", attempt: 1 },
        { filename: "screen.png", kind: "screenshot", case_id: "TC-001", platform: "web", attempt: 1, step: 1 },
        { filename: "other.png", kind: "screenshot", case_id: "TC-002", platform: "web", attempt: 1, step: 1 },
      ],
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
  const mount = document.createElement("div");
  document.body.append(mount);
  const root = createRoot(mount);
  try {
    await act(async () => root.render(<I18nProvider><AutoTestPage workspaceId="ws" onSettings={vi.fn()} onError={vi.fn()} /></I18nProvider>));
    const runningCard = mount.querySelector(".auto-test-progress")!;
    expect(runningCard.querySelector('[aria-current="step"]')?.textContent).toContain("Claiming Jira card");
    expect(runningCard.querySelector(".auto-test-stages")?.textContent).toContain("Preparing context");
    expect(mount.querySelectorAll(".auto-test-history tbody tr")).toHaveLength(2);
    expect(mount.querySelector(".auto-test-history tbody td")?.textContent).toBe("Running");
    expect(mount.querySelectorAll(".auto-test-delete:disabled")).toHaveLength(2);
    expect(mount.querySelector(".auto-test-delete")?.getAttribute("title")).toBe(messages.en.actionBusy);
    expect(mount.querySelectorAll(".auto-test-complete:disabled")).toHaveLength(2);
    expect(mount.querySelector('.auto-test-runs input:not([type="search"])')).toBeNull();
    expect(mount.querySelector(".auto-test-runs")?.textContent).not.toContain("Run pilot");
    expect(mount.querySelector(".auto-test-open")?.textContent).toContain("2 runs");
    expect(mount.querySelector(".auto-test-open")?.textContent).toContain("example.atlassian.net");
    await act(async () => runningCard.querySelector<HTMLButtonElement>(".panel-heading button")!.click());
    expect(stop).toHaveBeenCalledWith("ws", run.run_id);
    await act(async () => mount.querySelector<HTMLButtonElement>("#auto-test-progress-open")!.click());
    expect(history).toHaveBeenLastCalledWith("ws", run.run_id);
    const historyToggle = mount.querySelector<HTMLButtonElement>('[aria-controls="auto-test-attempts"]')!;
    expect(historyToggle.getAttribute("aria-expanded")).toBe("false");
    expect(mount.querySelector("#auto-test-attempts")).toBeNull();
    const caseRow = mount.querySelector<HTMLButtonElement>(".auto-test-case")!;
    expect(mount.querySelector("#auto-test-case-title")).toBeNull();
    expect(mount.querySelector(".auto-test-outcomes strong")?.textContent).toBe("1");
    expect(mount.querySelector(".auto-test-outcomes .is-passed strong")?.textContent).toBe("1");
    expect(mount.textContent).not.toContain("app@main (12345678)");
    expect(log).not.toHaveBeenCalled();
    await act(async () => mount.querySelector<HTMLButtonElement>(".auto-test-diagnostics button")!.click());
    expect(mount.querySelector("dialog")?.textContent).toContain("app@main (12345678)");
    expect(mount.textContent).toContain("Missing evidence");
    expect(log).toHaveBeenCalledWith("ws", run.run_id, expect.any(AbortSignal));
    expect(mount.querySelector(".auto-test-log")?.textContent).toBe("Fixture log: opening Chromium");
    await act(async () => mount.querySelector<HTMLButtonElement>("dialog button")!.click());
    await act(async () => caseRow.click());
    expect(mount.querySelector("#auto-test-case-title")?.textContent).toBe("Save draft");
    expect(mount.querySelectorAll(".auto-test-case-pager button:disabled")).toHaveLength(2);
    await caseDiagnostics(mount, true);
    expect(mount.querySelector(".auto-test-observations")?.textContent).toContain("Matched");
    expect(mount.textContent).toContain("Synthetic user");
    await caseDiagnostics(mount, false);
    expect(mount.textContent).toContain("A signed-in user can save a draft.");
    expect(mount.textContent).toContain("Click save");
    const thumbs = mount.querySelectorAll<HTMLButtonElement>(".auto-test-case-steps .auto-test-thumbnail");
    expect(thumbs).toHaveLength(1);
    await act(async () => thumbs[0].click());
    const gallery = mount.querySelector(".auto-test-lightbox")!;
    const photo = () => gallery.querySelector("img")?.getAttribute("src");
    const next = gallery.querySelector<HTMLButtonElement>('[aria-label="Next image"]')!;
    expect(gallery.textContent).toBe("");
    expect(photo()).toContain("screen.png?inline=true");
    await act(async () => next.click());
    expect(photo()).toContain("legacy.png?inline=true");
    expect(next.disabled).toBe(true);
    await act(async () => { gallery.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowLeft", bubbles: true })); });
    expect(photo()).toContain("screen.png?inline=true");
    await act(async () => mount.querySelector<HTMLButtonElement>('.auto-test-lightbox button[aria-label="Close"]')!.click());
    expect(mount.querySelector("#auto-test-case-title")?.textContent).toBe("Save draft");
    await act(async () => mount.querySelector<HTMLButtonElement>(".auto-test-case-view .auto-test-back")!.click());
    expect(document.activeElement).toBe(mount.querySelector(".auto-test-case"));
    await act(async () => historyToggle.click());
    expect(historyToggle.getAttribute("aria-expanded")).toBe("true");
    expect(mount.querySelectorAll(".auto-test-attempt-open")).toHaveLength(2);
    await act(async () => mount.querySelectorAll<HTMLButtonElement>(".auto-test-attempt-open")[1].click());
    expect(historyToggle.getAttribute("aria-expanded")).toBe("false");
    expect(document.activeElement).toBe(historyToggle);
    expect(mount.querySelectorAll(".auto-test-message")).toHaveLength(1);
    expect(mount.textContent).toContain(messages.en.buildBlocked);
    expect(mount.querySelector(".auto-test-outcomes")).toBeNull();
    expect(mount.querySelector('[role="tablist"]')).toBeNull();
    await act(async () => historyToggle.click());
    expect(mount.querySelector<HTMLButtonElement>(".auto-test-archive button")?.disabled).toBe(true);
    expect(mount.textContent).toContain("22s");
    expect(mount.querySelectorAll(".delivery-stage-duration")).toHaveLength(4);
    expect(mount.querySelector(".delivery-stage-duration")?.textContent).toBe("Not recorded");
    expect(mount.textContent).not.toContain("Checking issue");
    expect(mount.textContent).not.toContain("Click save");
    expect(mount.querySelectorAll(".auto-test-attempt-open")[1].getAttribute("aria-current")).toBe("true");
    await act(async () => { historyToggle.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })); });
    expect(historyToggle.getAttribute("aria-expanded")).toBe("false");
    await act(async () => { historyToggle.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })); });
    expect(document.activeElement?.id).toBe("auto-test-progress-open");
    expect(mount.querySelectorAll(".auto-test-toolbar button")).toHaveLength(1);
    expect(mount.querySelector(".auto-test-warning")).toBeNull();
  } finally {
    await act(async () => root.unmount());
    mount.remove();
    localStorage.removeItem("lumon.locale");
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  }
});

it("keeps the workflow in place when a run finishes and opens the latest report", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.useFakeTimers();
  vi.setSystemTime(new Date("2026-01-01T00:00:58Z"));
  localStorage.setItem("lumon.locale", "en");
  const run: AutoTestRun = {
    stage_timings: [
      { stage: "preflight", started_at: "2026-01-01T00:00:00Z", finished_at: "2026-01-01T00:00:00.300Z" },
      { stage: "claiming", started_at: "2026-01-01T00:00:00.300Z", finished_at: "2026-01-01T00:00:03Z" },
      { stage: "preparing", started_at: "2026-01-01T00:00:03Z", finished_at: "2026-01-01T00:00:10Z" },
      { stage: "testing", started_at: "2026-01-01T00:00:10Z", finished_at: null },
    ],
    run_id: "latest", issue_key: "QA-2", issue_title: "Submit survey", jira_site: "qa.atlassian.net",
    started_at: "2026-01-01T00:00:00Z", finished_at: null, status: "running", phase: "testing",
    detail: "Checking draft visibility", attempt_count: 1, stopping: false, publishable: false,
    counts: { not_run: 1 }, artifacts: [], jira: { status: "pending", detail: "", comment_id: null },
  };
  const done: AutoTestRun = {
    ...run, status: "completed", phase: "finished", finished_at: "2026-01-01T00:01:00Z", counts: { passed: 1 },
    stage_timings: run.stage_timings?.map(entry => ({ ...entry, finished_at: entry.finished_at ?? "2026-01-01T00:01:00Z" })),
  };
  vi.spyOn(dashboardApi, "autoTestSettings").mockResolvedValue({
    enabled: true, schedule_expression: "", jira_site: run.jira_site, jira_project: "QA",
    trigger_jql: "project = QA", qa_status: "QA", blocked_status: "Block",
  });
  const history = vi.spyOn(dashboardApi, "autoTestHistory");
  const idle = { active_run: null, attempts: [], poll: null, starting: false };
  history.mockResolvedValueOnce({ ...idle, active_run: run, runs: [run] })
    .mockResolvedValue({ ...idle, runs: [done], poll: { status: "idle", detail: "", checked_at: "2026-01-01T00:05:00Z" } });
  const report = vi.spyOn(dashboardApi, "autoTestRun").mockResolvedValue({
    ...done, model_name: "", pilot: false, revisions: [], criteria: [], builds: {}, gaps: [], cases: [],
  });
  const mount = document.createElement("div");
  const root = createRoot(mount);
  try {
    await act(async () => root.render(<I18nProvider><AutoTestPage workspaceId="ws" onSettings={vi.fn()} onError={vi.fn()} /></I18nProvider>));
    const flow = mount.querySelector(".auto-test-progress")!;
    const durations = () => Array.from(mount.querySelectorAll(".delivery-stage-duration"), node => node.textContent);
    expect(durations()).toEqual(["<1s", "2s", "7s", "48s"]);
    await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
    expect(durations().at(-1)).toBe("49s");
    expect(flow.textContent).toContain("Checking draft visibility");
    await act(async () => { await vi.advanceTimersByTimeAsync(2500); });
    expect(mount.querySelector(".auto-test-progress")).toBe(flow);
    expect(flow.querySelectorAll(".is-complete")).toHaveLength(4);
    expect(flow.querySelector('[aria-current="step"]')).toBeNull();
    expect(flow.querySelector(".panel-heading button")).toBeNull();
    expect(flow.querySelector(".status-pill")?.textContent).toBe("Completed");
    expect(mount.textContent).not.toContain(messages.en.idle);
    expect(flow.textContent).toContain("1m 00s");
    expect(durations().at(-1)).toBe("50s");
    expect(report).not.toHaveBeenCalled();
    history.mockResolvedValue({ ...idle, runs: [{ ...done, counts: { failed: 1 } }] });
    await act(async () => { await vi.advanceTimersByTimeAsync(2500); });
    expect(flow.querySelector(".is-failed")?.textContent).toContain("Testing");
    expect(flow.querySelector(".status-pill")?.textContent).toBe("Needs attention");
    const waiting = { ...done, pending_questions: ["Which draft?"], jira: { ...done.jira, comment_id: "123" } };
    history.mockResolvedValue({ ...idle, runs: [waiting] });
    report.mockResolvedValue({ ...waiting, model_name: "", pilot: false, revisions: [], criteria: [], builds: {}, gaps: [], cases: [] });
    await act(async () => { await vi.advanceTimersByTimeAsync(2500); });
    expect(flow.querySelector(".status-pill")?.textContent).toBe("Waiting for answers");
    expect(flow.querySelector(".is-blocked:not(.auto-test-dot)")?.textContent).toContain("Testing");
    await act(async () => flow.querySelector<HTMLButtonElement>(".auto-test-progress-open")!.click());
    expect(durations()).toEqual(["<1s", "2s", "7s", "50s"]);
    expect(report).toHaveBeenCalledWith("ws", "latest", expect.any(AbortSignal));
    expect(mount.querySelector(".auto-test-questions")?.textContent).toContain("Which draft?");
    expect(mount.querySelector(".auto-test-questions + a")?.getAttribute("href"))
      .toBe("https://qa.atlassian.net/browse/QA-2?focusedCommentId=123");
  } finally {
    await act(async () => root.unmount());
    vi.useRealTimers();
    localStorage.removeItem("lumon.locale");
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  }
});

it("shows only Settings and the missing setup step when the query is empty", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  localStorage.setItem("lumon.locale", "en");
  vi.spyOn(dashboardApi, "autoTestSettings").mockResolvedValue({
    enabled: false, schedule_expression: "*/5 * * * *", jira_site: "qa.atlassian.net", jira_project: "QA", trigger_jql: "",
    qa_status: "IN QA", blocked_status: "Block",
  });
  vi.spyOn(dashboardApi, "autoTestHistory").mockResolvedValue({ runs: [], active_run: null, attempts: [], poll: null, starting: false });
  const check = vi.spyOn(dashboardApi, "autoTestPreflight").mockResolvedValue({
    ready: false, checks: [
      { name: "Codex CLI", status: "ready", detail: "Codex CLI is signed in." },
      { name: "Repositories", status: "blocked", detail: "Select registered Workspace repositories." },
    ],
    qa_variables: { LUMON_QA_USER: true, LUMON_QA_PASSWORD: false },
  });
  const mount = document.createElement("div");
  document.body.append(mount);
  const root = createRoot(mount);
  const button = (label: string) => Array.from(mount.querySelectorAll("button")).find(item => item.textContent === label)!;
  try {
    await act(async () => root.render(<I18nProvider><AutoTestPage workspaceId="ws" onSettings={vi.fn()} onError={vi.fn()} /></I18nProvider>));
    expect(mount.querySelectorAll(".auto-test-stages li.is-pending")).toHaveLength(4);
    expect(mount.querySelector(".auto-test-progress button")).toBeNull();
    expect(mount.querySelector(".auto-test-schedule")).toBeNull();
    expect(button("Run now")).toBeUndefined();
    expect(button("Settings").disabled).toBe(false);
    expect(mount.querySelector(".auto-test-warning")?.textContent).toContain(messages.en.configure);
    expect(mount.querySelectorAll(".auto-test-toolbar button")).toHaveLength(1);
    expect(button("Check environment")).toBeUndefined();
    expect(check).not.toHaveBeenCalled();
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
    const search = () => mount.querySelector<HTMLInputElement>('.auto-test-runs input[type="search"]')!;
    async function enter(query: string): Promise<void> {
      await act(async () => {
        Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(search(), query);
        search().dispatchEvent(new Event("input", { bubbles: true }));
      });
    }
    await selectStatus("attention");
    expect(mount.querySelectorAll(".auto-test-open")).toHaveLength(1);
    expect(mount.querySelector(".auto-test-open")?.textContent).toContain("QA-6");
    expect(mount.querySelector(".auto-test-runs .status-pill")?.textContent).toBe("Needs attention");
    expect(mount.querySelector(".auto-test-progress .status-pill")?.textContent).toBe("Blocked");
    expect(mount.querySelector(".auto-test-progress-open")?.textContent).toContain("QA-5");
    expect(mount.querySelector(".auto-test-stages .is-complete")).toBeNull();
    await enter("  another ");
    expect(mount.querySelectorAll(".auto-test-open")).toHaveLength(1);
    await selectStatus("running");
    expect(mount.textContent).toContain("No matching test runs");
    await act(async () => mount.querySelector<HTMLButtonElement>(".auto-test-empty button")!.click());
    expect(search().value).toBe("");
    expect(filter().value).toBe("");
    expect(mount.querySelectorAll(".auto-test-open")).toHaveLength(2);
    await enter("qa-5");
    expect(mount.querySelectorAll(".auto-test-open")).toHaveLength(1);
    await selectStatus("blocked");
    expect(mount.querySelectorAll(".auto-test-open")).toHaveLength(1);
    expect(mount.querySelector(".auto-test-table-duration span")?.textContent).toBe("1m 15s");
    await act(async () => mount.querySelector<HTMLButtonElement>(".auto-test-open")!.click());
    expect(mount.querySelectorAll(".auto-test-case")).toHaveLength(3);
    expect(mount.querySelector(".auto-test-summary")?.textContent).toContain("iOS");
    expect(mount.querySelector(".auto-test-outcomes .is-blocked strong")?.textContent).toBe("3");
    expect(mount.querySelector(".auto-test-report select")).toBeNull();
    expect(mount.querySelector(".auto-test-panels h2")?.textContent).toContain("Test cases");
    expect(mount.querySelector(".auto-test-message")?.textContent).toBe(messages.en.buildBlocked);
    expect(mount.textContent).not.toContain("Missing dependency");
    await act(async () => mount.querySelector<HTMLButtonElement>(".auto-test-case")!.click());
    expect(mount.querySelector(".auto-test-message")?.textContent).toBe(messages.en.buildBlocked);
    expect(mount.textContent).not.toContain("Missing dependency");
    expect(mount.querySelector(".auto-test-observations")).toBeNull();
    await act(async () => mount.querySelector<HTMLButtonElement>('button[aria-label="Next case"]')!.click());
    await act(async () => mount.querySelector<HTMLButtonElement>('button[aria-label="Next case"]')!.click());
    expect(mount.querySelector(".auto-test-case-view .auto-test-message")?.textContent).toBe(messages.en.accountBlocked);
    expect(mount.textContent).not.toContain("Missing dependency");
    await act(async () => mount.querySelector<HTMLButtonElement>(".auto-test-case-view .auto-test-back")!.click());
    await act(async () => mount.querySelector<HTMLButtonElement>(".auto-test-toolbar .button-secondary")!.click());
    expect(onSettings).toHaveBeenCalledOnce();
    await act(async () => mount.querySelector<HTMLButtonElement>(".auto-test-back")!.click());
    expect(filter().value).toBe("blocked");
    expect(search().value).toBe("qa-5");
    expect(document.activeElement).toBe(mount.querySelector(".auto-test-open"));
  } finally {
    await act(async () => root.unmount());
    mount.remove();
    localStorage.removeItem("lumon.locale");
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  }
});

it("confirms the Jira target and keeps failed cases visible after manual completion", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  localStorage.setItem("lumon.locale", "en");
  const run: AutoTestRun = {
    run_id: "latest", issue_key: "QA-1", issue_title: "Save draft", jira_site: "qa.atlassian.net",
    started_at: "2026-01-01T00:00:00Z", finished_at: "2026-01-01T00:01:15Z", status: "completed",
    phase: "finished", detail: "", attempt_count: 2, stopping: false, publishable: true,
    counts: { failed: 1 }, manual_count: 1, artifacts: [], jira: { status: "published", detail: "", comment_id: "100" },
  };
  const pilot = { ...run, run_id: "pilot", pilot: true, issue_key: "QA-2" };
  let latest = run;
  vi.spyOn(dashboardApi, "autoTestSettings").mockResolvedValue({
    enabled: false, schedule_expression: "", jira_site: run.jira_site, jira_project: "QA",
    trigger_jql: "", qa_status: "QA", blocked_status: "Block", done_status: "Accepted",
  });
  vi.spyOn(dashboardApi, "autoTestHistory").mockImplementation(async () => ({
    runs: [latest, pilot], active_run: null, attempts: [], poll: null, starting: false,
  }));
  const confirm = vi.spyOn(window, "confirm").mockReturnValueOnce(false).mockReturnValue(true);
  const complete = vi.spyOn(dashboardApi, "completeAutoTestCard").mockRejectedValueOnce(new Error("No transition"))
    .mockImplementation(async () => {
      latest = { ...run, jira: { ...run.jira, done_confirmed: true, manually_completed_at: "2026-01-02T00:00:00Z" } };
    });
  const onError = vi.fn();
  const mount = document.createElement("div");
  const root = createRoot(mount);
  try {
    await act(async () => root.render(<I18nProvider><AutoTestPage workspaceId="ws" onSettings={vi.fn()} onError={onError} /></I18nProvider>));
    expect(mount.querySelectorAll(".auto-test-complete")).toHaveLength(1);
    const mark = mount.querySelector<HTMLButtonElement>('[aria-label="Mark QA-1 as completed"]')!;
    await act(async () => mark.click());
    expect(confirm).toHaveBeenCalledWith(expect.stringMatching(/QA-1.*Accepted/));
    expect(complete).not.toHaveBeenCalled();
    await act(async () => mark.click());
    expect(onError).toHaveBeenLastCalledWith(expect.any(String));
    expect(mount.querySelector(".auto-test-history .status-pill")?.textContent).toBe(messages.en.attention);
    await act(async () => mark.click());
    expect(complete).toHaveBeenLastCalledWith("ws", "latest", "Accepted");
    expect(mount.querySelector(".auto-test-complete")).toBeNull();
    const filter = mount.querySelector<HTMLSelectElement>("#auto-test-filter")!;
    await act(async () => {
      filter.value = "completed";
      filter.dispatchEvent(new Event("change", { bubbles: true }));
    });
    expect(mount.querySelectorAll(".auto-test-open")).toHaveLength(1);
    expect(mount.querySelector(".auto-test-history .status-pill")?.textContent).toBe(messages.en.manuallyCompleted);
    expect(mount.querySelector(".auto-test-result-summary .is-failed")?.textContent).toBe("1 Failed");
    expect(mount.querySelector(".auto-test-result-summary .is-manual")?.textContent).toBe("1 Manual tests");
  } finally {
    await act(async () => root.unmount());
    localStorage.removeItem("lumon.locale");
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  }
});

it.each([1, 2])("deletes only the confirmed issue from the list with %i local runs", async count => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  localStorage.setItem("lumon.locale", "en");
  const run: AutoTestRun = {
    run_id: "latest", issue_key: "QA-1", issue_title: "Save draft", jira_site: "qa.atlassian.net",
    started_at: "2026-01-01T00:00:00Z", finished_at: "2026-01-01T00:01:15Z", status: "stopped",
    phase: "finished", detail: "", attempt_count: count, stopping: true,
    publishable: false, counts: {}, artifacts: [], jira: { status: "pending", detail: "", comment_id: null },
  };
  const other = { ...run, run_id: "other", jira_site: "other.example.org" };
  const attempts = [run, { ...run, run_id: "older" }].slice(0, count);
  let archived = false;
  let changed = count > 1;
  vi.spyOn(dashboardApi, "autoTestSettings").mockResolvedValue({
    enabled: false, schedule_expression: "", jira_site: run.jira_site, jira_project: "QA",
    trigger_jql: "", qa_status: "QA", blocked_status: "Block",
  });
  vi.spyOn(dashboardApi, "autoTestHistory").mockImplementation(async (_, issueRunId) => ({
    runs: archived ? [other] : [run, other], active_run: null, poll: null, starting: false,
    attempts: issueRunId === run.run_id ? (changed ? [...attempts, { ...run, run_id: "new" }] : attempts) : [],
  }));
  const confirm = vi.spyOn(window, "confirm").mockReturnValueOnce(false).mockReturnValue(true);
  const reset = vi.spyOn(dashboardApi, "resetAutoTestCard");
  const remove = vi.spyOn(dashboardApi, "deleteAutoTestCard").mockRejectedValueOnce(new Error("Busy"))
    .mockImplementation(async () => { archived = true; });
  const onError = vi.fn();
  const mount = document.createElement("div");
  document.body.append(mount);
  const root = createRoot(mount);
  const buttons = () => mount.querySelectorAll<HTMLButtonElement>(".auto-test-delete");
  try {
    await act(async () => root.render(<I18nProvider><AutoTestPage workspaceId="ws" onSettings={vi.fn()} onError={onError} /></I18nProvider>));
    expect(buttons()[0].getAttribute("aria-label")).toBe("Delete test history for QA-1");
    expect(buttons()[1].disabled).toBe(true);
    expect(buttons()[1].title).toBe(messages.en.actionScope);
    await act(async () => buttons()[0].click());
    expect(confirm).toHaveBeenCalledWith(expect.stringContaining(`Permanently delete test history for QA-1? All local runs (${count})`));
    expect(remove).not.toHaveBeenCalled();
    if (changed) {
      await act(async () => buttons()[0].click());
      expect(onError).toHaveBeenLastCalledWith(messages.en.historyChanged);
      expect(remove).not.toHaveBeenCalled();
      changed = false;
    }
    await act(async () => buttons()[0].click());
    expect(onError).toHaveBeenLastCalledWith(expect.any(String));
    expect(buttons()).toHaveLength(2);
    await act(async () => buttons()[0].click());
    expect(reset).not.toHaveBeenCalled();
    expect(remove).toHaveBeenLastCalledWith("ws", "latest", attempts.map(item => item.run_id));
    expect(buttons()).toHaveLength(1);
    expect(buttons()[0].disabled).toBe(true);
    expect(mount.querySelector(".auto-test-reset-done")?.textContent).toContain("Removed QA-1");
    expect(document.activeElement?.id).toBe("auto-test-runs-title");
  } finally {
    await act(async () => root.unmount());
    mount.remove();
    localStorage.removeItem("lumon.locale");
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  }
});

it("keeps attempts visible if reset fails and returns to history without starting a test on success", async () => {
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
  const start = vi.spyOn(dashboardApi, "startAutoTest").mockResolvedValue({ accepted: true });
  const onError = vi.fn();
  const mount = document.createElement("div");
  document.body.append(mount);
  const root = createRoot(mount);
  const button = (label: string) => Array.from(mount.querySelectorAll("button")).find(item => item.textContent === label)!;
  try {
    await act(async () => root.render(<I18nProvider><AutoTestPage workspaceId="ws" onSettings={vi.fn()} onError={onError} /></I18nProvider>));
    await act(async () => mount.querySelector<HTMLButtonElement>(".auto-test-open")!.click());
    expect(button("Reset")).toBeUndefined();
    await act(async () => mount.querySelector<HTMLButtonElement>("#auto-test-attempts-title")!.click());
    expect(mount.querySelector(".auto-test-archive")?.textContent).toContain(messages.en.archive);
    await act(async () => button("Reset").click());
    expect(confirm).toHaveBeenCalledWith(expect.stringContaining("QA-1"));
    expect(reset).not.toHaveBeenCalled();
    await act(async () => button("Reset").click());
    expect(onError).toHaveBeenLastCalledWith(expect.any(String));
    expect(mount.querySelectorAll(".auto-test-attempt-open")).toHaveLength(2);
    await act(async () => button("Reset").click());
    expect(reset).toHaveBeenLastCalledWith("ws", "latest", ["latest", "older"]);
    expect(mount.querySelector(".auto-test-open")).toBeNull();
    expect(mount.querySelector(".auto-test-reset-done")?.textContent).toBe("QA-1 reset.");
    expect(document.activeElement?.id).toBe("auto-test-runs-title");
    expect(start).not.toHaveBeenCalled();
  } finally {
    await act(async () => root.unmount());
    mount.remove();
    localStorage.removeItem("lumon.locale");
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  }
});

it.each(["en", "zh-CN", "zh-TW"] as const)("keeps superseded cases outside totals and previews evidence in %s", async locale => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  localStorage.setItem("lumon.locale", locale);
  const copy = messages[locale];
  const item: AutoTestCaseDetail = {
    case_id: "TC-007", title: "Verify draft", status: "passed", detail: "OK", path: "Happy",
    primary_platform: "web", platforms: ["web"], ac_refs: ["AC-3"], preconditions: "", test_data: "",
    steps: [], expected: "Saved", observations: [], artifacts: [
      { kind: "video", case_id: "TC-007", platform: "web", filename: "test.webm", step: 2, attempt: 2, purpose: "diagnostic", target: "Portal" },
      { kind: "screenshot", case_id: "TC-007", platform: "web", filename: "test.png", attempt: 1 },
    ],
  };
  const run: AutoTestRunDetail = {
    run_id: "retry", issue_key: "QA-1", issue_title: "Edit draft", jira_site: "qa.test",
    started_at: "2026-01-01T00:00:00Z", finished_at: null, status: "completed", phase: "finished",
    attempt_count: 1, stopping: false, publishable: false, artifacts: [], model_name: "private-model", pilot: false,
    jira: { status: "published", detail: "", comment_id: null }, revisions: [], builds: {}, detail: "", counts: { passed: 1 },
    cases: [{ ...item, case_id: "TC-003", title: "First try", status: "blocked", superseded_by: item.case_id,
      artifacts: [], detail: "Traceback: timeout" }, item],
    criteria: [{ id: "AC-3", quote: "Edit a draft", gap: null }], gaps: [],
  };
  vi.spyOn(dashboardApi, "autoTestRun").mockResolvedValue(run);
  const open = vi.fn();
  const mount = document.createElement("div");
  document.body.append(mount);
  const root = createRoot(mount);
  const render = (caseId?: string) => act(async () => root.render(<I18nProvider>
    <AutoTestReport run={run} copy={copy} workspaceId="ws" date={new Intl.DateTimeFormat(locale)} now={Date.parse("2026-01-01T00:01:00Z")}
      pending={false} busy={false} perform={vi.fn()} onSelectCase={open} caseId={caseId} />
  </I18nProvider>));
  try {
    await render();
    expect(mount.querySelector(".auto-test-outcomes strong")?.textContent).toBe("1");
    expect(mount.querySelector(".auto-test-outcomes .is-blocked")).toBeNull();
    expect(mount.textContent).not.toContain("TC-003");
    expect(mount.textContent).not.toContain("private-model");
    const preview = mount.querySelector<HTMLButtonElement>(".auto-test-row .auto-test-file-preview")!;
    expect(preview.getAttribute("aria-label")).toContain(copy.previewVideo);
    expect(preview.title).toContain(`Verify draft · Web · Portal · ${copy.step} 2 · #2 · ${copy.diagnosticOnly}`);
    expect(preview.querySelector(".auto-test-diagnostic-mark")).not.toBeNull();
    await act(async () => preview.click());
    expect(mount.querySelector("dialog video")?.getAttribute("src")).toContain("test.webm?inline=true");
    expect(open).not.toHaveBeenCalled();
    await act(async () => mount.querySelector<HTMLButtonElement>("dialog button")!.click());
    const toggle = mount.querySelector<HTMLButtonElement>(".auto-test-superseded button")!;
    expect(toggle.textContent).toContain(copy.superseded);
    await act(async () => toggle.click());
    expect(toggle.getAttribute("aria-expanded")).toBe("true");
    await act(async () => mount.querySelector<HTMLButtonElement>("#auto-test-open-case-TC-003")!.click());
    expect(open).toHaveBeenCalledWith("TC-003");
    await render("TC-003");
    expect(mount.textContent).not.toContain("Traceback");
    expect(mount.querySelector(".auto-test-message")?.textContent).toBe(copy.replaced);
    await act(async () => mount.querySelector<HTMLButtonElement>("#auto-test-replacement-case")!.click());
    expect(open.mock.lastCall?.[0]).toBe("TC-007");
  } finally {
    await act(async () => root.unmount());
    mount.remove();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    localStorage.clear();
  }
});

it("keeps only measured stages when a worker exits or a Jira claim fails", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  const start = "2026-01-01T00:00:00Z";
  const claim = "2026-01-01T00:00:02Z";
  const run: AutoTestRun = {
    run_id: "lost", issue_key: "QA-3", issue_title: "Edit", jira_site: "qa.test",
    started_at: start, finished_at: "2026-01-02T00:00:00Z", status: "interrupted", phase: "claiming",
    stage_timings: [
      { stage: "preflight", started_at: start, finished_at: claim },
      { stage: "claiming", started_at: claim, finished_at: null },
    ],
    detail: "", attempt_count: 1, stopping: false, publishable: false,
    counts: {}, artifacts: [], jira: { status: "pending", detail: "", comment_id: null },
  };
  const mount = document.createElement("div");
  const root = createRoot(mount);
  const render = (receipt: AutoTestRun) => act(async () => root.render(
    <RunStages run={receipt} now={Date.parse("2026-01-03T00:00:00Z")} copy={messages.en} />
  ));
  try {
    await render(run);
    expect(runDuration(run, Date.now())).toBe("—");
    expect(mount.querySelector(".is-stopped .delivery-stage-duration")?.textContent).toBe("Not recorded");
    expect(mount.querySelectorAll(".is-pending .delivery-stage-duration")).toHaveLength(0);
    const finished = "2026-01-01T00:00:05Z";
    await render({ ...run, status: "blocked", phase: "finished", finished_at: finished,
      stage_timings: run.stage_timings?.map(entry => ({ ...entry, finished_at: entry.finished_at ?? finished })),
    });
    expect(mount.querySelector(".is-complete .delivery-stage-duration")?.textContent).toBe("2s");
    expect(mount.querySelector(".is-blocked .delivery-stage-duration")?.textContent).toBe("3s");
    expect(mount.querySelectorAll(".is-pending")).toHaveLength(2);
  } finally {
    await act(async () => root.unmount());
    vi.unstubAllGlobals();
  }
});

it("displays preconditions, test data, actual results and backend JSON evidence in case view", async () => {
  const backendArtifact: AutoTestRun["artifacts"][number] = {
    filename: "TC-001-sync.json",
    kind: "record",
    case_id: "TC-001",
    platform: "backend",
    target: "order-service",
    step: 1,
    attempt: 1,
    purpose: "acceptance",
    ac_refs: ["AC-1"],
    simulated: false,
    sha256: "a".repeat(64),
    summary: "[API · DEV · order-service] HTTP 200 returned synced=12.",
  };
  const backendCase: AutoTestCaseDetail = {
    case_id: "TC-001",
    title: "Trigger order sync API in DEV and verify COMPLETED log",
    path: "Happy",
    primary_platform: "backend",
    platforms: ["backend"],
    targets: [["backend", "order-service"]],
    ac_refs: ["AC-1"],
    preconditions: "Valid DEV admin session obtained from Admin Portal.",
    test_data: "batch_qa_1225 cleaned up after run.",
    steps: [{ platform: "backend", target: "order-service", action: "POST /api/v1/orders/sync" }],
    expected: "HTTP 200 with synced=12 and COMPLETED log.",
    status: "passed",
    simulated: false,
    detail: "Passed",
    observations: [{
      platform: "backend",
      target: "order-service",
      expected: "HTTP 200 with synced=12 and COMPLETED log.",
      actual: "HTTP 200 returned synced=12; DB row COMPLETED.",
      matched: true,
    }],
    artifacts: [backendArtifact],
  };
  const run: AutoTestRunDetail = {
    run_id: "backend-run",
    issue_key: "MBPAS-1729",
    issue_title: "Order sync backend bug",
    jira_site: "qa.test",
    started_at: "2026-12-25T00:00:00Z",
    finished_at: "2026-12-25T00:02:00Z",
    status: "completed",
    phase: "finished",
    attempt_count: 1,
    stopping: false,
    publishable: false,
    artifacts: [backendArtifact],
    model_name: "gpt-6.3-astra",
    pilot: false,
    jira: { status: "published", detail: "", comment_id: "300" },
    revisions: [],
    builds: {},
    detail: "",
    counts: { passed: 1 },
    cases: [backendCase],
    criteria: [{ id: "AC-1", quote: "Order sync writes COMPLETED log.", gap: null }],
    gaps: [],
  };
  vi.spyOn(dashboardApi, "autoTestRun").mockResolvedValue(run);
  const fetchSpy = vi.spyOn(globalThis, "fetch").mockResolvedValue(
    new Response(JSON.stringify({ environment: "DEV", source: "api", observed: "synced=12" }), { status: 200 })
  );
  const mount = document.createElement("div");
  document.body.append(mount);
  const root = createRoot(mount);
  try {
    await act(async () => {
      root.render(
        <I18nProvider>
          <AutoTestReport
            run={run}
            workspaceId="ws-1"
            copy={messages.en}
            date={new Intl.DateTimeFormat("en")}
            now={Date.parse("2026-12-25T00:02:00Z")}
            pending={false}
            busy={false}
            perform={async fn => { await fn(); return true; }}
            caseId="TC-001"
            onSelectCase={() => {}}
          />
        </I18nProvider>
      );
    });
    expect(mount.textContent).toContain("Backend · order-service");
    expect(mount.textContent).toContain("Valid DEV admin session obtained from Admin Portal.");
    expect(mount.textContent).toContain("batch_qa_1225 cleaned up after run.");
    expect(mount.textContent).toContain("HTTP 200 returned synced=12; DB row COMPLETED.");
    const recordBtn = mount.querySelector<HTMLButtonElement>(
      'dialog.auto-test-case-view button[aria-label*="View backend evidence"]'
    )!;
    expect(recordBtn).not.toBeNull();
    expect(recordBtn.textContent).toContain("[API · DEV · order-service] HTTP 200 returned synced=12.");
    await act(async () => recordBtn.click());
    expect(fetchSpy).toHaveBeenCalledWith(expect.stringContaining("TC-001-sync.json?inline=true"), expect.any(Object));
    expect(mount.querySelector(".auto-test-record-json")?.textContent).toContain('"observed": "synced=12"');
  } finally {
    fetchSpy.mockRestore();
    await act(async () => root.unmount());
    mount.remove();
  }
});
