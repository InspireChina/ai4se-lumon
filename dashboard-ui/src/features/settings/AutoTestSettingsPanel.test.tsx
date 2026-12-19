import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, expect, it, vi } from "vitest";
import { dashboardApi } from "../../app/api";
import { I18nProvider } from "../../shared/i18n";
import type { AutoTestSettings, JiraColumn } from "../../shared/types";
import { useJiraColumns } from "./jiraColumns";
import { AutoTestSettingsPanel } from "./AutoTestSettingsPanel";

const saved: AutoTestSettings = {
  enabled: false, schedule_expression: "*/5 * * * *", jira_site: "test.atlassian.net", jira_project: "TEST",
  trigger_jql: "project = TEST", qa_status: "IN QA", blocked_status: "Block",
};
const choices: JiraColumn[] = [
  { label: "Done", status: "Done", aliases: [] },
  { label: "In QA", status: "IN QA", aliases: [] },
  { label: "Block", status: "Block (migrated)", aliases: ["Block"] },
];

afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); localStorage.clear(); });

function setup() {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  localStorage.setItem("lumon.locale", "en");
  const mount = document.createElement("div");
  const root = createRoot(mount);
  const save = vi.fn().mockResolvedValue(true);
  const dirty = vi.fn();
  function Panel({ project }: { project: string }) {
    const board = useJiraColumns("ws", saved.jira_site, project);
    return <AutoTestSettingsPanel workspaceId="ws" board={board} settings={saved} onSave={save} onDirtyChange={dirty} />;
  }
  const render = (project: string) => act(async () => {
    root.render(<I18nProvider><Panel project={project} /></I18nProvider>);
  });
  const controls = () => mount.querySelectorAll<HTMLSelectElement>("#auto-test-schedule-form select");
  const retry = () => act(async () => mount.querySelector<HTMLButtonElement>(".at-jira-notice button")!.click());
  return { mount, render, controls, retry, save, dirty, unmount: () => act(async () => root.unmount()) };
}

it("keeps saved values on errors, retries, and lets two columns swap without a duplicate save", async () => {
  const lookup = vi.spyOn(dashboardApi, "autoTestJiraColumns").mockRejectedValueOnce(new Error("offline"))
    .mockResolvedValueOnce([]).mockResolvedValue(choices);
  const ui = setup();
  try {
    await ui.render("");
    expect(lookup).not.toHaveBeenCalled();
    await ui.render("TEST");
    const [qa, blocked] = ui.controls();
    expect(qa.disabled && blocked.disabled).toBe(true);
    expect(blocked.selectedOptions[0].text).toBe("Block");
    expect(ui.mount.textContent).toContain("Couldn’t load Jira columns");
    await ui.retry();
    expect(ui.mount.textContent).toContain("No board columns");
    await ui.retry();
    expect(ui.dirty).toHaveBeenLastCalledWith(false);
    expect(blocked.value).toBe("Block (migrated)");
    const change = (field: HTMLSelectElement, value: string) => act(async () => {
      field.value = value;
      field.dispatchEvent(new Event("change", { bubbles: true }));
    });
    await change(qa, "Block (migrated)");
    const submit = ui.mount.querySelector<HTMLButtonElement>("#auto-test-schedule-form button[type=submit]")!;
    expect(submit.disabled).toBe(true);
    expect(ui.mount.textContent).toContain("Select three different");
    await change(blocked, "IN QA");
    expect(submit.disabled).toBe(false);
    await change(ui.controls()[2], "IN QA");
    expect(submit.disabled).toBe(true);
    expect(ui.save).not.toHaveBeenCalled();
  } finally {
    await ui.unmount();
  }
});

it("ignores late results from the old project and never substitutes the first column", async () => {
  let complete!: (options: JiraColumn[]) => void;
  const pending = new Promise<JiraColumn[]>(resolve => { complete = resolve; });
  const lookup = vi.spyOn(dashboardApi, "autoTestJiraColumns").mockReturnValueOnce(pending)
    .mockResolvedValue([{ label: "Ready", status: "To Do", aliases: [] }]);
  const ui = setup();
  try {
    await ui.render("OLD");
    const [qa] = ui.controls();
    expect(qa.disabled).toBe(true);
    await ui.render("NEW");
    expect(lookup.mock.calls[0][1].aborted).toBe(true);
    await act(async () => complete(choices));
    expect(qa.value).toBe("");
    expect(qa.selectedOptions[0].disabled).toBe(true);
    expect(Array.from(qa.options, option => option.text)).toEqual(["IN QA", "Ready"]);
    expect(ui.mount.textContent).toContain("no longer on the board");
    expect(ui.dirty).toHaveBeenLastCalledWith(false);
    expect(ui.save).not.toHaveBeenCalled();
  } finally {
    await ui.unmount();
  }
});

it("runs environment checks only on request inside test tools", async () => {
  vi.spyOn(dashboardApi, "autoTestJiraColumns").mockResolvedValue(choices);
  const check = vi.spyOn(dashboardApi, "autoTestPreflight").mockResolvedValue({
    ready: false, checks: [{ name: "iOS", status: "blocked", detail: "Check Computer Use" }],
    qa_variables: { LUMON_QA_PASSWORD: false },
  });
  const ui = setup();
  try {
    await ui.render("TEST");
    const tools = ui.mount.querySelector(".auto-test-tools")!;
    expect(check).not.toHaveBeenCalled();
    await act(async () => tools.querySelector<HTMLButtonElement>('[aria-label="Check environment"]')!.click());
    expect(check).toHaveBeenCalledWith("ws");
    expect(tools.textContent).toContain("Check Computer Use");
    expect(tools.textContent).toContain("LUMON_QA_PASSWORDMissing");
    expect(tools.textContent).toContain("Workflow");
  } finally {
    await ui.unmount();
  }
});

it("shows all three actions together and keeps the preview and checks below them", async () => {
  vi.spyOn(dashboardApi, "autoTestJiraColumns").mockResolvedValue(choices);
  vi.spyOn(dashboardApi, "previewJql").mockResolvedValue({
    issues: [{ key: "TEST-1", summary: "Example" }], error: null,
  });
  vi.spyOn(dashboardApi, "autoTestPreflight").mockResolvedValue({
    ready: true, checks: [{ name: "Web", status: "ready", detail: "Web is ready" }], qa_variables: {},
  });
  const ui = setup();
  try {
    await ui.render("TEST");
    const tools = ui.mount.querySelector(".auto-test-tools")!;
    const buttons = [...tools.querySelectorAll<HTMLButtonElement>(".jql-preview > button")];
    expect(buttons.map(button => button.textContent)).toEqual(["Preview JQL", "Check environment", "Workflow"]);
    expect(buttons.every(button => button.type === "button" && !button.closest("details"))).toBe(true);
    await act(async () => buttons[0].click());
    await act(async () => buttons[1].click());
    expect(tools.textContent).toContain("TEST-1");
    expect(tools.textContent).toContain("Web is ready");
    expect(buttons[2].getAttribute("aria-haspopup")).toBe("dialog");
    expect(ui.save).not.toHaveBeenCalled();
  } finally {
    await ui.unmount();
  }
});
