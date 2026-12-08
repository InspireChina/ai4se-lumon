import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { I18nProvider, translate } from "../../shared/i18n";
import type { WorkspaceSettings } from "../../shared/types";
import { AutoScanSettingsPanel } from "./AutoScanSettingsPanel";

it.each(["en", "zh-CN", "zh-TW"] as const)("saves the Jira Bug switch in %s", async (locale) => {
  const settings: WorkspaceSettings = {
    workspace_id: "workspace-id",
    feishu_webhook: { enabled: true, configured: true, masked_url: null },
    auto_delivery: { enabled: false, trigger_hooks: [], schedule_expression: "*/5 * * * *", jira_site: "", trigger_jql: "", publish_mode: "local", target_branch: "" },
    jira: { site: "test.atlassian.net", project: "TEST", configured: true },
    auto_scan: { enabled: true, create_jira_bugs: true, schedule_expression: "0 12 * * 1-5", lookback_days: 7, workflow_description: "Review confirmed bugs only." },
  };
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  const onSave = vi.fn().mockResolvedValue(true);
  const onDirtyChange = vi.fn();
  try {
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
    localStorage.setItem("lumon.locale", locale);
    const render = async (next: WorkspaceSettings) => act(async () => root.render(<I18nProvider><AutoScanSettingsPanel
      settings={next} onSave={onSave} onDirtyChange={onDirtyChange}
    /></I18nProvider>));
    await render(settings);
    expect(container.querySelector(".settings-description, .field-help")).toBeNull();
    const helpButtons = container.querySelectorAll<HTMLButtonElement>(".field-help-toggle");
    expect(helpButtons).toHaveLength(3);
    for (const button of helpButtons) {
      const help = document.getElementById(button.getAttribute("aria-controls")!)!;
      expect(help.hidden).toBe(true);
      expect(help.parentElement).toBe(document.body);
      expect(help.textContent?.trim()).not.toBe("");
      await act(async () => button.click());
      expect(help.hidden).toBe(false);
      await act(async () => document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" })));
      expect(help.hidden).toBe(true);
    }
    for (const id of ["auto-scan-lookback", "auto-scan-schedule"]) {
      expect(container.querySelector(`#${id}`)?.getAttribute("aria-describedby")).toBe(`${id}-help`);
    }
    expect(onSave).not.toHaveBeenCalled();
    expect(onDirtyChange).toHaveBeenLastCalledWith(false);
    expect(container.querySelector("#auto-scan-description")).toBeNull();
    const field = container.querySelector<HTMLInputElement>("#auto-scan-create-jira-bugs")!;
    const save = container.querySelector<HTMLButtonElement>(".settings-actions button")!;
    expect(field.labels?.[0].textContent).toBe(translate(locale, "settings.autoScanCreateJiraBugs"));
    expect(field.getAttribute("role")).toBe("switch");
    expect(field.checked).toBe(true);
    expect(field.getAttribute("aria-describedby")).toBeNull();
    expect(container.querySelector("textarea")).toBeNull();
    expect(save.disabled).toBe(true);
    expect(save.textContent).toBe({ en: "Save", "zh-CN": "保存", "zh-TW": "儲存" }[locale]);

    await act(async () => field.click());
    await act(async () => save.click());
    expect(onSave).toHaveBeenLastCalledWith({
      feishu_webhook: { enabled: true },
      auto_scan: { enabled: true, lookback_days: 7, schedule_expression: "0 12 * * 1-5", create_jira_bugs: false },
    });
    const disabled = { ...settings, auto_scan: { ...settings.auto_scan, create_jira_bugs: false } };
    await render(disabled);
    expect(field.checked).toBe(false);
    expect(save.disabled).toBe(true);

    await act(async () => field.click());
    await act(async () => save.click());
    expect(onSave).toHaveBeenLastCalledWith({
      feishu_webhook: { enabled: true },
      auto_scan: { enabled: true, lookback_days: 7, schedule_expression: "0 12 * * 1-5", create_jira_bugs: true },
    });
    expect(onDirtyChange).toHaveBeenLastCalledWith(false);
    await render({ ...disabled, workspace_id: "unconfigured", jira: undefined });
    expect(field.disabled).toBe(true);
    expect(container.querySelector("#auto-scan-jira-setup")?.textContent).toBe(translate(locale, "settings.autoScanJiraSetup"));
  } finally {
    await act(async () => root.unmount());
    container.remove();
    vi.unstubAllGlobals();
    localStorage.removeItem("lumon.locale");
  }
});
