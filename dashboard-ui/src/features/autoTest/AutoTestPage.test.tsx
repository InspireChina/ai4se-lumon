import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { dashboardApi } from "../../app/api";
import { I18nProvider } from "../../shared/i18n";
import type { AutoTestRun, AutoTestRunDetail } from "../../shared/types";
import { AutoTestPage } from "./AutoTestPage";

it("shows claiming and run provenance, gaps, cases, and case evidence", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  localStorage.setItem("lumon.locale", "en");
  const run: AutoTestRun = {
    run_id: "run", issue_key: "QA-1", issue_title: "Draft", jira_site: "example.atlassian.net",
    started_at: "2026-01-01T00:00:00Z", status: "running", phase: "claiming", detail: "",
    stopping: false, publishable: false, counts: {}, artifacts: [],
    jira: { status: "pending", detail: "", comment_id: null },
  };
  const detail: AutoTestRunDetail = {
    ...run, finished_at: null, model_name: "model", pilot: false,
    revisions: [{ repository: "app", branch: "main", sha: "1234567890" }],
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
  vi.spyOn(dashboardApi, "autoTestHistory").mockResolvedValue({ runs: [run], poll: null, starting: false });
  vi.spyOn(dashboardApi, "autoTestRun").mockResolvedValue(detail);
  vi.spyOn(dashboardApi, "autoTestWorkflow").mockResolvedValue({ source: "@startuml\nA -> B: Test\n@enduml", revision: "r", saved: false });
  vi.spyOn(dashboardApi, "validateAutoTestWorkflow").mockResolvedValue();
  const mount = document.createElement("div");
  document.body.append(mount);
  const root = createRoot(mount);
  try {
    await act(async () => root.render(<I18nProvider><AutoTestPage workspaceId="ws" onSettings={vi.fn()} onError={vi.fn()} /></I18nProvider>));
    expect(mount.textContent).toContain("Claiming Jira card");
    await act(async () => mount.querySelector<HTMLButtonElement>(".auto-test-open")!.click());
    expect(mount.textContent).toContain("app@main (12345678)");
    expect(mount.textContent).toContain("Missing evidence");
    expect(mount.textContent).toContain("Synthetic user");
    expect(mount.textContent).toContain("Click save");
    await act(async () => Array.from(mount.querySelectorAll("button")).find((button) => button.textContent === "Screenshot")!.click());
    expect(mount.querySelector('dialog img')?.getAttribute("src")).toContain("screen.png?inline=true");
    await act(async () => mount.querySelector<HTMLButtonElement>(".auto-test-back")!.click());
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
