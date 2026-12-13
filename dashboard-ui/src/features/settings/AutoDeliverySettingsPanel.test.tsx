import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { I18nProvider } from "../../shared/i18n";
import type { WorkspaceSettings } from "../../shared/types";
import { AutoDeliverySettingsPanel } from "./AutoDeliverySettingsPanel";

const board = { configured: true, retry: vi.fn(), columns: [
  { label: "In Dev", status: "In Progress", aliases: [] },
  { label: "DEV DONE", status: "DEV DONE", aliases: [] },
  { label: "Block", status: "Block (migrated)", aliases: ["Block"] },
] };

it.each(["en", "zh-CN", "zh-TW"] as const)("saves a multiline trigger query and supports clearing it while disabled in %s", async (locale) => {
  const settings: WorkspaceSettings = {
    workspace_id: "workspace-id",
    feishu_webhook: { enabled: true, configured: true, masked_url: null },
    auto_delivery: { enabled: false, schedule_expression: "*/5 * * * *", jira_site: "", trigger_jql: "", publish_mode: "branch", target_branch: "" },
    auto_scan: { enabled: false, create_jira_bugs: false, schedule_expression: "0 12 * * 1-5", lookback_days: 7, workflow_description: "Review confirmed bugs only." },
  };
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  const onSave = vi.fn().mockResolvedValue(true);
  const onDirtyChange = vi.fn();
  const query = "project = TEST\nAND status = Open";
  try {
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
    vi.stubGlobal("innerWidth", 400);
    vi.stubGlobal("innerHeight", 240);
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
      if (this.classList.contains("field-help-toggle")) return new DOMRect(365, 200, 28, 28);
      if (this.classList.contains("field-help-tooltip")) return new DOMRect(0, 0, 360, 70);
      return new DOMRect();
    });
    localStorage.setItem("lumon.locale", locale);
    const render = async (next: WorkspaceSettings) => act(async () => root.render(<I18nProvider><AutoDeliverySettingsPanel board={board}
      settings={next} onSave={onSave} onDirtyChange={onDirtyChange}
    /></I18nProvider>));
    await render(settings);
    expect(container.querySelector(".settings-description")).toBeNull();
    expect(container.querySelector("#auto-delivery-hooks")).toBeNull();
    const field = container.querySelector<HTMLTextAreaElement>("#auto-delivery-jql")!;
    const save = container.querySelector<HTMLButtonElement>(".settings-actions .button-primary")!;
    expect(field.value).toBe("");
    expect(document.querySelector("#auto-delivery-target-help")?.textContent).toContain("lumon/delivery-<Story key>");
    expect(document.body.textContent).not.toContain("codex/delivery-");
    expect(field.maxLength).toBe(8000);
    expect(field.getAttribute("aria-describedby")).toBe("auto-delivery-jql-help");
    expect(field.classList.contains("mono")).toBe(true);
    expect(field.placeholder).toContain("openSprints()");
    expect(save.disabled).toBe(true);
    expect(save.textContent).toBe({ en: "Save", "zh-CN": "保存", "zh-TW": "儲存" }[locale]);

    const helpButtons = Array.from(container.querySelectorAll<HTMLButtonElement>(".field-help-toggle"));
    expect(helpButtons).toHaveLength(5);
    for (const button of helpButtons) {
      const helpId = button.getAttribute("aria-controls")!;
      const help = document.querySelector<HTMLParagraphElement>(`#${helpId}`)!;
      const label = button.parentElement!.querySelector<HTMLLabelElement>("label")!;
      const control = container.querySelector<HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement>(`#${label.htmlFor}`)!;
      expect(control.labels).toContain(label);
      expect(control.getAttribute("aria-describedby")).toBe(helpId);
      expect(button.getAttribute("aria-describedby")).toBe(helpId);
      expect(help.getAttribute("role")).toBe("tooltip");
      expect(help.parentElement).toBe(document.body);
      expect(container.contains(help)).toBe(false);
      expect(button.getAttribute("aria-label")).toContain({ en: "Help", "zh-CN": "说明", "zh-TW": "說明" }[locale]);
      expect(button.type).toBe("button");
      expect(button.getAttribute("aria-expanded")).toBe("false");
      expect(help.hidden).toBe(true);
      await act(async () => button.dispatchEvent(new MouseEvent("mouseover", { bubbles: true })));
      expect(help.hidden).toBe(true);
      button.focus();
      await act(async () => button.click());
      expect(document.activeElement).toBe(button);
      expect(button.getAttribute("aria-expanded")).toBe("true");
      expect(help.hidden).toBe(false);
      expect(help.style.left).toBe("28px");
      expect(help.style.top).toBe("122px");
      expect(help.textContent?.trim()).not.toBe("");
      await act(async () => button.click());
      expect(button.getAttribute("aria-expanded")).toBe("false");
      expect(help.hidden).toBe(true);
    }
    const scheduleHelp = helpButtons[0]!;
    await act(async () => scheduleHelp.click());
    await act(async () => document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })));
    expect(scheduleHelp.getAttribute("aria-expanded")).toBe("false");
    const tooltip = document.querySelector<HTMLParagraphElement>("#auto-delivery-schedule-help")!;
    expect(tooltip.hidden).toBe(true);
    await act(async () => scheduleHelp.click());
    await act(async () => tooltip.dispatchEvent(new Event("pointerdown", { bubbles: true })));
    expect(tooltip.hidden).toBe(false);
    await act(async () => tooltip.dispatchEvent(new Event("scroll")));
    expect(tooltip.hidden).toBe(false);
    await act(async () => document.body.dispatchEvent(new Event("pointerdown", { bubbles: true })));
    expect(tooltip.hidden).toBe(true);
    await act(async () => scheduleHelp.click());
    await act(async () => field.focus());
    expect(tooltip.hidden).toBe(true);
    await act(async () => scheduleHelp.click());
    await act(async () => window.dispatchEvent(new Event("resize")));
    expect(tooltip.hidden).toBe(true);
    await act(async () => scheduleHelp.click());
    await act(async () => document.dispatchEvent(new Event("scroll")));
    expect(tooltip.hidden).toBe(true);
    expect(onSave).not.toHaveBeenCalled();
    expect(onDirtyChange).toHaveBeenLastCalledWith(false);
    expect(save.disabled).toBe(true);

    const fill = async (text: string) => act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(field, text);
      field.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await fill(query);
    await act(async () => save.click());
    const deliveryControls = { enabled: false, schedule_expression: "*/5 * * * *", publish_mode: "branch", target_branch: "", trigger_jql: "" };
    expect(onSave).toHaveBeenLastCalledWith({
      auto_delivery: { ...deliveryControls, trigger_jql: query },
    });
    await render({ ...settings, auto_delivery: { ...settings.auto_delivery, trigger_jql: query } });
    expect(field.value).toBe(query);
    expect(save.disabled).toBe(true);

    await fill(" \n ");
    await act(async () => save.click());
    expect(onSave).toHaveBeenLastCalledWith({
      auto_delivery: { ...deliveryControls },
    });
    expect(onDirtyChange).toHaveBeenLastCalledWith(false);
    const fields = container.querySelectorAll<HTMLSelectElement>(".delivery-statuses select");
    const choose = (index: number, value: string) => act(async () => {
      fields[index].value = value;
      fields[index].dispatchEvent(new Event("change", { bubbles: true }));
    });
    expect(fields[0].options[1].text).toBe("In Dev");
    await choose(0, "In Progress");
    expect(save.disabled).toBe(true);
    await choose(1, "In Progress");
    await choose(2, "Block (migrated)");
    expect(save.disabled).toBe(true);
    await choose(1, "DEV DONE");
    expect(save.disabled).toBe(false);
    await act(async () => save.click());
    const statuses = { start: "In Progress", done: "DEV DONE", blocked: "Block (migrated)" };
    expect(onSave).toHaveBeenLastCalledWith({ auto_delivery: { ...deliveryControls, statuses } });
    await render({ ...settings, auto_delivery: { ...settings.auto_delivery, statuses } });
    await choose(0, "");
    expect(save.disabled).toBe(true);
    await choose(1, "");
    await choose(2, "");
    await act(async () => save.click());
    expect(onSave).toHaveBeenLastCalledWith({ auto_delivery: { ...deliveryControls, statuses: null } });
  } finally {
    await act(async () => root.unmount());
    container.remove();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    localStorage.removeItem("lumon.locale");
  }
});

it("saves only the delivery notification preference and retains it while the webhook is off", async () => {
  const settings: WorkspaceSettings = {
    workspace_id: "notifications",
    feishu_webhook: { enabled: true, configured: true, masked_url: null },
    auto_delivery: {
      enabled: true,
      schedule_expression: "*/5 * * * *", jira_site: "team.atlassian.net", trigger_jql: "project = TEAM",
      publish_mode: "local", target_branch: "",
    },
    auto_scan: { enabled: false, create_jira_bugs: false, schedule_expression: "0 12 * * 1-5", lookback_days: 7, workflow_description: "" },
  };
  const container = document.createElement("div");
  const root = createRoot(container);
  const onSave = vi.fn().mockResolvedValueOnce(false).mockResolvedValue(true);
  const onDirtyChange = vi.fn();
  const render = (next: WorkspaceSettings) => act(async () => root.render(<I18nProvider>
    <AutoDeliverySettingsPanel board={board} settings={next} onSave={onSave} onDirtyChange={onDirtyChange} />
  </I18nProvider>));
  try {
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
    localStorage.setItem("lumon.locale", "en");
    await render(settings);
    const toggle = container.querySelector<HTMLInputElement>("#auto-delivery-feishu")!;
    const save = container.querySelector<HTMLButtonElement>(".settings-actions .button-primary")!;
    expect(toggle.checked).toBe(true);
    expect(toggle.labels?.[0].textContent).toBe("Feishu notifications");
    await act(async () => toggle.click());
    expect(onDirtyChange).toHaveBeenLastCalledWith(true);
    await act(async () => save.click());
    expect(onSave).toHaveBeenCalledExactlyOnceWith({ auto_delivery: { feishu_notifications: false } });
    expect(save.disabled).toBe(false);
    expect(toggle.checked).toBe(false);
    await act(async () => save.click());
    await render({
      ...settings,
      feishu_webhook: { ...settings.feishu_webhook, enabled: false },
      auto_delivery: { ...settings.auto_delivery, feishu_notifications: false },
    });
    expect(save.disabled).toBe(true);
    expect(toggle.checked).toBe(false);
    await act(async () => toggle.click());
    expect(container.querySelector("#auto-delivery-feishu-setup")?.textContent).toContain("General");
    await act(async () => save.click());
    expect(onSave).toHaveBeenLastCalledWith({ auto_delivery: { feishu_notifications: true } });
  } finally {
    await act(async () => root.unmount());
    vi.unstubAllGlobals();
    localStorage.removeItem("lumon.locale");
  }
});

it("requires saved Jira settings before enabling and retains publication edits after a failed save", async () => {
  const settings: WorkspaceSettings = {
    workspace_id: "workspace-id",
    feishu_webhook: { enabled: false, configured: false, masked_url: null },
    auto_delivery: { enabled: false, schedule_expression: "*/5 * * * *", jira_site: "", trigger_jql: "", publish_mode: "local", target_branch: "" },
    auto_scan: { enabled: false, create_jira_bugs: false, schedule_expression: "0 12 * * 1-5", lookback_days: 7, workflow_description: "Review bugs only." },
  };
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  const onSave = vi.fn().mockResolvedValue(false);
  const onDirtyChange = vi.fn();
  try {
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
    localStorage.setItem("lumon.locale", "en");
    await act(async () => root.render(<I18nProvider><AutoDeliverySettingsPanel board={board}
      settings={settings} onSave={onSave} onDirtyChange={onDirtyChange}
    /></I18nProvider>));
    const policy = container.querySelector<HTMLSelectElement>("#auto-delivery-publish-mode")!;
    const save = container.querySelector<HTMLButtonElement>(".settings-actions .button-primary")!;
    const toggle = container.querySelector<HTMLInputElement>('[role="switch"]')!;
    expect(policy.value).toBe("local");
    expect(Array.from(policy.options, (option) => option.value)).toEqual(["local", "branch", "pr", "direct"]);
    expect(container.querySelector("#auto-delivery-jira-site")).toBeNull();
    expect(container.querySelector("#auto-delivery-jql")).not.toBeNull();
    expect(container.querySelector("#auto-delivery-target-branch")).toBeNull();
    await act(async () => toggle.click());
    expect(save.disabled).toBe(true);
    expect(container.querySelector('[role="status"]')?.textContent).toContain("before enabling");
    await act(async () => toggle.click());
    await act(async () => { policy.value = "pr"; policy.dispatchEvent(new Event("change", { bubbles: true })); });
    const fill = async (id: string, text: string) => act(async () => {
      const field = container.querySelector<HTMLInputElement | HTMLTextAreaElement>(id)!;
      const prototype = field instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
      Object.getOwnPropertyDescriptor(prototype, "value")!.set!.call(field, text);
      field.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await fill("#auto-delivery-jql", "project = TEST AND Flagged = Impediment");
    await fill("#auto-delivery-target-branch", "release");
    await act(async () => save.click());
    expect(onSave).toHaveBeenLastCalledWith({
      auto_delivery: {
        enabled: false, schedule_expression: "*/5 * * * *",
        publish_mode: "pr", target_branch: "release", trigger_jql: "project = TEST AND Flagged = Impediment",
      },
    });
    expect(save.disabled).toBe(false);
    expect(container.querySelector<HTMLInputElement>("#auto-delivery-target-branch")!.value).toBe("release");
    expect(onDirtyChange).toHaveBeenLastCalledWith(true);
    expect(onSave.mock.calls[0][0]).not.toHaveProperty("auto_scan");
  } finally {
    await act(async () => root.unmount());
    container.remove();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    localStorage.removeItem("lumon.locale");
  }
});
