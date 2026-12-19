import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, expect, it, vi } from "vitest";
import { dashboardApi } from "../../app/api";
import { I18nProvider, type Locale } from "../../shared/i18n";
import type { FlowDocument, FlowRun } from "../../shared/types";
import { FlowsPage } from "./FlowsPage";

const flow: FlowDocument = {
  flow_id: "auto-guard", name: "Auto Guard", enabled: true, brief: "Inspect production.",
  path: "lumon/flows/auto-guard.md", valid: true, error: null,
  content: '# Auto Guard\n\nRead-only review.',
  schedule_enabled: true, schedule_expression: "0 10 * * 1-5",
};

afterEach(() => { vi.useRealTimers(); vi.restoreAllMocks(); vi.unstubAllGlobals(); localStorage.clear(); });

async function renderFlow(document: FlowDocument | null, locale: Locale = "en", initialDocumentId?: string, extra: FlowDocument[] = []) {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  localStorage.setItem("lumon.locale", locale);
  const requests = vi.fn(async (path: string) => {
    if (path.endsWith("/runs/latest")) return new Response("null");
    const plan = extra.find((item) => path.endsWith(`/flows/${item.flow_id}`));
    if (plan) return new Response(JSON.stringify(plan));
    if (path.endsWith("/flows")) return new Response(JSON.stringify(document ? [document, ...extra] : extra));
    if (path.endsWith("/flows/auto-guard")) return new Response(JSON.stringify(document));
    throw new Error(`Unexpected request: ${path}`);
  });
  vi.stubGlobal("fetch", requests);
  const container = window.document.createElement("div");
  const root = createRoot(container);
  const onDirtyChange = vi.fn();
  const onError = vi.fn();
  const onNotice = vi.fn();
  await act(async () => root.render(<I18nProvider><FlowsPage
    workspaceId="workspace-one" initialDocumentId={initialDocumentId}
    onDirtyChange={onDirtyChange} onNotice={onNotice} onError={onError}
  /></I18nProvider>));
  return { container, root, onDirtyChange, onError, onNotice, requests };
}

it.each(["en", "zh-CN", "zh-TW"] as const)("keeps the Schedule and Markdown tabs independent in %s", async (locale) => {
  const save = vi.spyOn(dashboardApi, "updateFlowSchedule").mockImplementation(async (_workspaceId, _flowId, enabled, expression) => (
    { ...flow, schedule_enabled: enabled, schedule_expression: expression }
  ));
  const { container, root, onDirtyChange, onError, requests } = await renderFlow(flow, locale);
  try {
    const panel = container.querySelector<HTMLElement>(".flow-schedule-panel")!;
    const preview = container.querySelector<HTMLElement>(".flow-markdown-preview")!;
    const input = panel.querySelector<HTMLInputElement>("#flow-schedule-expression")!;
    const toggle = panel.querySelector<HTMLInputElement>('[role="switch"]')!;
    const saveSchedule = panel.querySelector<HTMLButtonElement>(".settings-actions button")!;
    const saveDocument = container.querySelector<HTMLButtonElement>(".flow-editor-actions .button-primary")!;
    const [documentTab, markdownTab, scheduleTab] = container.querySelectorAll<HTMLButtonElement>(".flow-view-toggle button");
    expect(panel.closest(".flow-editor-panel")).not.toBeNull();
    expect(panel.closest("[hidden]")).not.toBeNull();
    expect(preview.textContent).toContain("Read-only review.");
    await act(async () => scheduleTab.click());
    expect(panel.closest("[hidden]")).toBeNull();
    expect(container.querySelector(".flow-markdown-preview")).toBeNull();
    expect(panel.querySelector(".status-pill")).toBeNull();
    expect(panel.querySelector("#flow-schedule-help")).toBeNull();
    expect(panel.querySelectorAll(".field-help")).toHaveLength(0);
    expect(panel.textContent).not.toContain("Use five-field cron");
    expect(panel.textContent).not.toContain("Run this exact Workflow periodically");
    expect(toggle.checked).toBe(true);
    expect(saveSchedule.disabled).toBe(true);
    expect(saveDocument.disabled).toBe(true);

    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, "0 11 * * 1-5");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    expect(saveSchedule.disabled).toBe(false);
    expect(saveDocument.disabled).toBe(true);
    expect(onDirtyChange).toHaveBeenLastCalledWith(true);
    await act(async () => markdownTab.click());
    expect(container.querySelector(".flow-editor")).not.toBeNull();
    expect(input.value).toBe("0 11 * * 1-5");
    await act(async () => documentTab.click());
    expect(input.value).toBe("0 11 * * 1-5");
    expect(save).not.toHaveBeenCalled();

    await act(async () => scheduleTab.click());
    save.mockRejectedValueOnce(new Error("Schedule could not be saved."));
    await act(async () => saveSchedule.click());
    expect(onError).toHaveBeenCalledWith("Schedule could not be saved.");
    expect(input.value).toBe("0 11 * * 1-5");
    expect(saveSchedule.disabled).toBe(false);
    expect(onDirtyChange).toHaveBeenLastCalledWith(true);
    await act(async () => saveSchedule.click());
    expect(save).toHaveBeenLastCalledWith("workspace-one", "auto-guard", true, "0 11 * * 1-5");
    expect(saveSchedule.disabled).toBe(true);
    expect(onDirtyChange).toHaveBeenLastCalledWith(false);

    await act(async () => toggle.click());
    expect(toggle.checked).toBe(false);
    expect(panel.querySelector(".status-pill")).toBeNull();
    await act(async () => saveSchedule.click());
    expect(save).toHaveBeenLastCalledWith("workspace-one", "auto-guard", false, "0 11 * * 1-5");

    await act(async () => markdownTab.click());
    const editor = container.querySelector<HTMLTextAreaElement>(".flow-editor")!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(editor, "# Updated plan");
      editor.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => scheduleTab.click());
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, "0 12 * * 1-5");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => saveSchedule.click());
    await act(async () => markdownTab.click());
    expect(container.querySelector<HTMLTextAreaElement>(".flow-editor")?.value).toBe("# Updated plan");
    expect(saveDocument.disabled).toBe(false);
    expect(onDirtyChange).toHaveBeenLastCalledWith(true);
    expect(requests).toHaveBeenCalledTimes(3);
  } finally {
    await act(async () => root.unmount());
  }
});

it.each([
  ["en", "Run now", "Running…"],
  ["zh-CN", "立即运行", "运行中…"],
  ["zh-TW", "立即執行", "執行中…"],
] as const)("runs the saved workflow without enabling its schedule in %s", async (locale, label, runningLabel) => {
  vi.useFakeTimers();
  const receipt: FlowRun = {
    run_id: "run-1", flow_id: "auto-guard", status: "running", started_at: new Date().toISOString(),
    finished_at: null, diagnostic: "", output_markdown: "",
  };
  const latest = vi.spyOn(dashboardApi, "latestFlowRun").mockResolvedValue(null);
  let finish!: (value: FlowRun) => void;
  const run = vi.spyOn(dashboardApi, "runFlow").mockImplementation(() => new Promise((resolve) => { finish = resolve; }));
  const save = vi.spyOn(dashboardApi, "updateFlowSchedule");
  const { container, root, onNotice, onError } = await renderFlow({ ...flow, schedule_enabled: false }, locale);
  try {
    const button = Array.from(container.querySelectorAll<HTMLButtonElement>("button")).find((item) => item.textContent === label)!;
    expect(button.disabled).toBe(false);
    await act(async () => { button.click(); button.click(); });
    expect(run).toHaveBeenCalledExactlyOnceWith("workspace-one", "auto-guard");
    expect(button.disabled).toBe(true);
    expect(button.textContent).toBe(runningLabel);
    latest.mockResolvedValue(receipt);
    await act(async () => finish(receipt));
    expect(button.disabled).toBe(true);
    latest.mockResolvedValue({ ...receipt, status: "completed", output_markdown: "<img src=x> Draft" });
    await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
    const output = container.querySelector(".flow-run-result")!;
    expect(output.closest("[hidden]")).toBeNull();
    expect(output.textContent).toContain("<img src=x> Draft");
    expect(output.querySelector("img")).toBeNull();
    expect(button.disabled).toBe(false);
    expect(onNotice).not.toHaveBeenCalled();
    expect(save).not.toHaveBeenCalled();
    expect(container.querySelector<HTMLInputElement>('[role="switch"]')?.checked).toBe(false);
    run.mockRejectedValueOnce(new Error("This Workflow already has a run in progress."));
    await act(async () => button.click());
    expect(onError).toHaveBeenCalledWith("This Workflow already has a run in progress.");
    expect(button.disabled).toBe(false);
    expect(onNotice).not.toHaveBeenCalled();
    await act(async () => container.querySelectorAll<HTMLButtonElement>(".flow-view-toggle button")[1].click());
    const editor = container.querySelector<HTMLTextAreaElement>(".flow-editor")!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(editor, "# Unsaved instructions");
      editor.dispatchEvent(new Event("input", { bubbles: true }));
    });
    expect(button.disabled).toBe(true);
    expect(run).toHaveBeenCalledTimes(2);
  } finally {
    await act(async () => root.unmount());
  }
});

it("does not run disabled or unsaved draft workflows", async () => {
  const run = vi.spyOn(dashboardApi, "runFlow");
  const { container, root } = await renderFlow({ ...flow, enabled: false });
  try {
    const button = Array.from(container.querySelectorAll<HTMLButtonElement>("button")).find((item) => item.textContent === "Run now")!;
    expect(button.disabled).toBe(true);
    await act(async () => button.click());
    await act(async () => container.querySelector<HTMLButtonElement>(".resource-page-heading .button-primary")!.click());
    expect(container.querySelector(".flow-schedule-panel")).toBeNull();
    expect(run).not.toHaveBeenCalled();
  } finally {
    await act(async () => root.unmount());
  }
});

it.each([false, true])("keeps disabled or invalid workflows from being scheduled (valid=%s)", async (valid) => {
  const save = vi.spyOn(dashboardApi, "updateFlowSchedule");
  const { container, root } = await renderFlow({ ...flow, enabled: false, valid });
  try {
    const toggle = container.querySelector<HTMLInputElement>('.flow-schedule-panel [role="switch"]');
    if (valid) {
      expect(toggle?.disabled).toBe(true);
      expect(container.querySelector(".flow-schedule-panel")?.textContent).toContain("Enable this Workflow before scheduling it.");
    } else {
      expect(container.querySelector(".flow-schedule-panel")).toBeNull();
    }
    expect(save).not.toHaveBeenCalled();
  } finally {
    await act(async () => root.unmount());
  }
});

function planningFlow(id: string, name: string): FlowDocument {
  return {
    ...flow, flow_id: id, name, path: `lumon/flows/${id}.md`,
    content: `---\nid = "${id}"\nname = "${name}"\nenabled = true\nbrief = "Draft"\nplanning_skill = "${id}"\n---\n# ${name}`,
    schedule_enabled: false, schedule_expression: "0 8 * * *",
  };
}

const story = planningFlow("lumon-story-planning", "Story Planning");
const technical = planningFlow("lumon-technical-planning", "Technical Planning");

it.each([story, technical])("edits $name as a workspace file without changing Skills", async (plan) => {
  const { container, root, requests } = await renderFlow(null, "en", undefined, [plan]);
  try {
    expect(container.querySelector(".flow-editor-path")?.textContent).toBe(plan.path);
    const tabs = container.querySelectorAll<HTMLButtonElement>(".flow-view-toggle button");
    expect([...tabs].map((tab) => tab.textContent)).toEqual(["Document", "Markdown", "Schedule"]);
    await act(async () => tabs[1].click());
    const editor = container.querySelector<HTMLTextAreaElement>(".flow-editor")!;
    expect(editor.readOnly).toBe(false);
    expect(editor.value).toBe(plan.content);
    expect(container.querySelector(".flow-editor-actions")?.textContent).toContain("Delete");
    await act(async () => container.querySelector<HTMLButtonElement>(".flow-editor-actions button")!.click());
    expect(requests).toHaveBeenCalledWith(`/api/workspaces/workspace-one/flows/${plan.flow_id}`,
      expect.objectContaining({ method: "PUT", body: expect.stringContaining("enabled = false") }));
    expect(requests.mock.calls.every(([url]) => !url.includes("/skills"))).toBe(true);
  } finally {
    await act(async () => root.unmount());
  }
});

it("protects unsaved workspace edits when opening a planning workflow", async () => {
  const { container, root, onDirtyChange } = await renderFlow(flow, "en", undefined, [story, technical]);
  try {
    await act(async () => container.querySelector<HTMLButtonElement>(".resource-heading-actions .button-primary")!.click());
    const editor = container.querySelector(".flow-editor");
    expect(editor).not.toBeNull();
    const confirm = vi.spyOn(window, "confirm").mockReturnValueOnce(false).mockReturnValueOnce(true);
    const plan = container.querySelectorAll<HTMLButtonElement>(".flow-row")[1];
    await act(async () => plan.click());
    expect(container.querySelector(".flow-editor")).toBe(editor);
    expect(onDirtyChange).toHaveBeenLastCalledWith(true);
    await act(async () => plan.click());
    expect(confirm).toHaveBeenCalledTimes(2);
    expect(container.querySelector(".flow-editor-heading h2")?.textContent).toBe("Story Planning");
    expect(onDirtyChange).toHaveBeenLastCalledWith(false);
  } finally {
    await act(async () => root.unmount());
  }
});

it("opens planning schedules from Overview and keeps saved changes per workflow", async () => {
  const savedStory = { ...story };
  const save = vi.spyOn(dashboardApi, "updateFlowSchedule").mockImplementation(async (_, id, enabled, expression) => (
    Object.assign(savedStory, { flow_id: id, schedule_enabled: enabled, schedule_expression: expression })
  ));
  const { container, root, onError, onDirtyChange } = await renderFlow(flow, "en", story.flow_id, [savedStory, technical]);
  try {
    const rows = container.querySelectorAll<HTMLButtonElement>(".flow-row");
    const toggle = () => container.querySelector<HTMLInputElement>('.flow-schedule-panel [role="switch"]')!;
    const cron = () => container.querySelector<HTMLInputElement>("#flow-schedule-expression")!;
    const scheduleTab = () => container.querySelectorAll<HTMLButtonElement>(".flow-view-toggle button")[2];
    expect(scheduleTab().getAttribute("aria-pressed")).toBe("true");
    expect(toggle().checked).toBe(false);
    expect(save).not.toHaveBeenCalled();
    await act(async () => toggle().click());
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(cron(), "0 9 * * 1-5");
      cron().dispatchEvent(new Event("input", { bubbles: true }));
    });
    expect(container.querySelector<HTMLButtonElement>(".flow-editor-actions button")!.disabled).toBe(true);
    await act(async () => container.querySelector<HTMLButtonElement>(".flow-schedule-panel button")!.click());
    expect(save).toHaveBeenCalledWith("workspace-one", story.flow_id, true, "0 9 * * 1-5");
    expect(onDirtyChange).toHaveBeenLastCalledWith(false);
    await act(async () => rows[2].click());
    await act(async () => scheduleTab().click());
    expect(toggle().checked).toBe(false);
    expect(cron().value).toBe(technical.schedule_expression);
    await act(async () => rows[1].click());
    await act(async () => scheduleTab().click());
    expect(toggle().checked).toBe(true);
    expect(cron().value).toBe("0 9 * * 1-5");
    expect(onError).not.toHaveBeenCalled();
  } finally {
    await act(async () => root.unmount());
  }
});

it("shows planning results and diagnostics only for the selected workflow", async () => {
  vi.spyOn(dashboardApi, "latestFlowRun").mockImplementation(async (_, id) => ({
    flow_id: id, run_id: id, status: id === story.flow_id ? "completed" : "failed",
    started_at: new Date().toISOString(), finished_at: new Date().toISOString(),
    output_markdown: id === story.flow_id ? "# Story draft" : "",
    diagnostic: id === story.flow_id ? "" : "No planning input",
  }));
  const { container, root } = await renderFlow(flow, "en", undefined, [story, technical]);
  try {
    const rows = container.querySelectorAll<HTMLButtonElement>(".flow-row");
    await act(async () => rows[1].click());
    expect(container.querySelector(".flow-run-result pre")?.textContent).toBe("# Story draft");
    await act(async () => rows[2].click());
    expect(container.querySelector(".flow-run-result [role=alert]")?.textContent).toBe("No planning input");
    expect(container.textContent).not.toContain("# Story draft");
  } finally {
    await act(async () => root.unmount());
  }
});
