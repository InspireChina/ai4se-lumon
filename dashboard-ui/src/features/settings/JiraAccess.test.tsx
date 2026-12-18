import { act, useState } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { dashboardApi } from "../../app/api";
import { I18nProvider } from "../../shared/i18n";
import type { JqlPreviewResult, WorkspaceSettings } from "../../shared/types";
import { JqlPreview } from "./JqlPreview";
import { WorkspaceSettingsPanels, type SettingsSection } from "./WorkspaceSettingsPanels";

beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  localStorage.setItem("lumon.locale", "en");
});
afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); localStorage.clear(); });

it("requires shared Jira and TWG, keeps drafts across setup, and allows scans without Jira", async () => {
  const settings: WorkspaceSettings = {
    workspace_id: "one", feishu_webhook: { enabled: false, configured: false, masked_url: null },
    auto_delivery: { enabled: false, schedule_expression: "", jira_site: "old.atlassian.net", trigger_jql: "status=Open", publish_mode: "local", target_branch: "" },
    auto_scan: { enabled: false, lookback_days: 7, create_jira_bugs: false, schedule_expression: "0 12 * * *", workflow_description: "" },
  };
  vi.spyOn(dashboardApi, "autoTestSettings").mockResolvedValue({
    enabled: false, schedule_expression: "", jira_site: "old.atlassian.net", jira_project: "OLD",
    trigger_jql: "status=Ready", qa_status: "QA", blocked_status: "Block",
  });
  const setup = vi.spyOn(dashboardApi, "getSetup").mockResolvedValue({
    ready: true, hosts: [], agent_configured: true,
    checks: [{ name: "twg", state: "needs_login", action: "twg login --force", documentation_url: null, required: false }],
  });
  const columns = vi.spyOn(dashboardApi, "autoTestJiraColumns").mockResolvedValue([]);
  const save = vi.fn().mockResolvedValue(true);
  function Panels({ configured }: { configured: boolean }) {
    const [section, select] = useState<SettingsSection>("auto-delivery");
    return <WorkspaceSettingsPanels section={section} onSelect={select} agentDirty={false}
      settings={{ ...settings, jira: { site: "team.atlassian.net", project: "TEAM", configured } }}
      onDirtyChange={vi.fn()} onError={vi.fn()} onSave={save} onSaveAutoTest={vi.fn()} onTest={vi.fn()}>
      {null}
    </WorkspaceSettingsPanels>;
  }
  const host = document.body.appendChild(document.createElement("div"));
  const root = createRoot(host);
  const render = (configured: boolean) => act(async () => root.render(<I18nProvider><Panels configured={configured} /></I18nProvider>));
  const click = (selector: string) => act(async () => host.querySelector<HTMLElement>(selector)!.click());
  const active = '[role="tabpanel"]:not([hidden])';
  try {
    await render(false);
    expect(host.querySelector(active)?.textContent).toContain("Set the Jira site");
    expect(host.querySelector(active)?.textContent).toContain("Sign in to TWG");
    const draft = host.querySelector<HTMLTextAreaElement>("#auto-delivery-jql")!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(draft, "status=Draft");
      draft.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await click(active + " .jira-actions button:last-child");
    expect(document.activeElement?.id).toBe("jira-site");
    await click('[role="tab"][id$="-auto-scan"]');
    expect(host.querySelector<HTMLInputElement>("#auto-scan-create-jira-bugs")?.disabled).toBe(true);
    await click(active + " .settings-toggle input");
    await click(active + " .settings-actions button");
    expect(save).toHaveBeenCalledWith(expect.objectContaining({ auto_scan: expect.objectContaining({ enabled: true, create_jira_bugs: false }) }));
    await click(active + " .jira-actions button:first-child");
    expect(document.activeElement?.id).toBe("setup-twg");
    await render(true);
    await click('[role="tab"][id$="-auto-test"]');
    expect(host.querySelector(active)?.textContent).toContain("TEAM");
    expect(host.querySelector<HTMLButtonElement>(active + " .jql-preview button")?.disabled).toBe(true);
    expect(columns).not.toHaveBeenCalled();
    await click(active + " .jira-actions button:first-child");
    setup.mockResolvedValue({ ready: true, hosts: [], agent_configured: true,
      checks: [{ name: "twg", state: "ready", action: null, documentation_url: null }] });
    await click(".setup-panel button");
    await click('[role="tab"][id$="-auto-delivery"]');
    expect(draft.value).toBe("status=Draft");
    expect(columns).toHaveBeenCalledTimes(1);
    expect(host.querySelector<HTMLButtonElement>(active + " .jql-preview button")?.disabled).toBe(false);
  } finally { await act(async () => root.unmount()); host.remove(); }
});

it("discards stale results and distinguishes an empty query result from a rejected one", async () => {
  const host = document.createElement("div");
  const root = createRoot(host);
  let finish!: (value: JqlPreviewResult) => void;
  const preview = vi.spyOn(dashboardApi, "previewJql")
    .mockReturnValueOnce(new Promise(resolve => { finish = resolve; }))
    .mockResolvedValueOnce({ issues: [], error: null })
    .mockResolvedValueOnce({ issues: [], error: "permission" })
    .mockResolvedValueOnce({ issues: [], error: "syntax" });
  const render = (jql: string) => act(async () => root.render(<I18nProvider>
    <JqlPreview workspaceId="one" source={{ site: "team.atlassian.net", project: "TEAM" }} jql={jql} />
  </I18nProvider>));
  const click = () => act(async () => host.querySelector("button")!.click());
  try {
    await render("status=Open");
    await click();
    await render("status=Ready");
    expect(preview.mock.calls[0][2].aborted).toBe(true);
    await click();
    await act(async () => finish({ issues: [{ key: "TEAM-2", summary: "stale" }], error: null }));
    expect(host.querySelector('[role="status"]')?.textContent).toContain("No matching issues");
    expect(host.querySelector("li")).toBeNull();
    await click();
    expect(host.querySelector('[role="alert"]')?.textContent).toContain("Access denied");
    await click();
    expect(host.querySelector('[role="alert"]')?.textContent).toContain("JQL syntax");
  } finally { await act(async () => root.unmount()); }
});
