import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { dashboardApi } from "../../app/api";
import { I18nProvider } from "../../shared/i18n";
import type { AutoTestRun, AutoTestRunDetail } from "../../shared/types";
import { AutoTestPage } from "./AutoTestPage";

it("opens the running issue and switches between its saved attempts", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  localStorage.setItem("lumon.locale", "en");
  const run: AutoTestRun = {
    run_id: "run", issue_key: "QA-1", issue_title: "Draft", jira_site: "example.atlassian.net",
    started_at: "2026-01-01T00:05:00Z", finished_at: null, status: "running", phase: "claiming", detail: "",
    attempt_count: 2,
    stopping: false, publishable: false, counts: {}, artifacts: [],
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
    expect(mount.querySelectorAll(".auto-test-history tbody tr")).toHaveLength(2);
    expect(mount.querySelector(".auto-test-open")?.textContent).toContain("2 runs");
    expect(mount.querySelector(".auto-test-open")?.textContent).toContain("example.atlassian.net");
    await act(async () => runningCard.querySelector<HTMLButtonElement>(".panel-heading button")!.click());
    expect(stop).toHaveBeenCalledWith("ws", run.run_id);
    await act(async () => mount.querySelector<HTMLButtonElement>("#auto-test-running-open")!.click());
    expect(history).toHaveBeenLastCalledWith("ws", run.run_id);
    expect(mount.querySelectorAll(".auto-test-attempt-open")).toHaveLength(2);
    expect(mount.textContent).toContain("app@main (12345678)");
    expect(mount.textContent).toContain("Missing evidence");
    expect(mount.textContent).toContain("Synthetic user");
    expect(mount.textContent).toContain("A signed-in user can save a draft.");
    expect(mount.textContent).toContain("Click save");
    await act(async () => Array.from(mount.querySelectorAll("button")).find((button) => button.textContent === "Screenshot")!.click());
    expect(mount.querySelector('dialog img')?.getAttribute("src")).toContain("screen.png?inline=true");
    await act(async () => mount.querySelector<HTMLButtonElement>('dialog button[aria-label="Close"]')!.click());
    await act(async () => mount.querySelectorAll<HTMLButtonElement>(".auto-test-attempt-open")[1].click());
    expect(mount.textContent).toContain("The first build was unavailable.");
    expect(mount.textContent).toContain("22s");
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
