import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { ApiError, dashboardApi } from "../../app/api";
import { I18nProvider } from "../../shared/i18n";
import { AutoTestWorkflowDialog } from "./AutoTestWorkflowDialog";

vi.mock("@plantuml/core", () => ({
  renderToString(lines: string[], onSuccess: (svg: string) => void): void {
    onSuccess(lines[1].includes("Bad syntax") ? "<svg>[From string (line 2) ] Syntax Error?</svg>" : "<svg><text>" + lines[1] + "</text></svg>");
  },
}));

it("previews edits, preserves the draft in expanded view, and saves the valid source", async () => {
  vi.useFakeTimers();
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  localStorage.setItem("lumon.locale", "en");
  const mount = document.createElement("div");
  document.body.append(mount);
  const root = createRoot(mount);
  const initial = "@startuml\nAlice -> Bob: First plan\n@enduml";
  const edited = "@startuml\nAlice -> Bob: Revised plan\n@enduml";
  vi.spyOn(dashboardApi, "autoTestWorkflow").mockResolvedValue({
    source: initial, revision: "initial-revision", saved: false,
  });
  vi.spyOn(dashboardApi, "validateAutoTestWorkflow").mockImplementation(async (_workspace, source) => {
    if (!source.endsWith("@enduml")) throw new ApiError(400, "Add @enduml.");
  });
  const save = vi.spyOn(dashboardApi, "saveAutoTestWorkflow").mockResolvedValue({
    source: edited, revision: "saved-revision", saved: true,
  });
  const preview = () => mount.querySelector("img")?.getAttribute("src") ?? "";
  const saveButton = () => mount.querySelector<HTMLButtonElement>(".auto-test-workflow-actions .button-primary")!;
  const input = (value: string) => act(async () => {
    const textarea = mount.querySelector("textarea")!;
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(textarea, value);
    textarea.dispatchEvent(new Event("input", { bubbles: true }));
  });
  const render = () => act(async () => vi.advanceTimersByTimeAsync(200));

  try {
    await act(async () => root.render(<I18nProvider><AutoTestWorkflowDialog workspaceId="demo" onClose={vi.fn()} /></I18nProvider>));
    await render();
    expect(decodeURIComponent(preview())).toContain("First plan");
    expect(mount.textContent).toContain("Default");
    await input("@startuml\nBad syntax\n@enduml");
    await render();
    expect(mount.querySelector("[role=alert]")?.textContent).toBe("Line 2: PlantUML syntax error.");
    expect(saveButton().disabled).toBe(true);
    expect(decodeURIComponent(preview())).toContain("First plan");

    await input("@startuml\nAlice -> Bob: Incomplete");
    expect(saveButton().disabled).toBe(true);
    await render();
    expect(mount.querySelector("[role=alert]")?.textContent).toBe("Add @enduml.");
    expect(decodeURIComponent(preview())).toContain("First plan");
    expect(save).not.toHaveBeenCalled();

    await input(edited);
    await render();
    expect(decodeURIComponent(preview())).toContain("Revised plan");
    expect(mount.querySelector("[role=alert]")).toBeNull();

    const expand = mount.querySelector<HTMLButtonElement>('button[aria-label="Expand diagram"]')!;
    await act(async () => expand.click());
    expect(expand.getAttribute("aria-label")).toBe("Collapse diagram");
    expect(mount.querySelector(".auto-test-workflow-source")?.hasAttribute("hidden")).toBe(true);
    expect(decodeURIComponent(preview())).toContain("Revised plan");
    await act(async () => {
      mount.querySelector("dialog")!.dispatchEvent(new Event("cancel", { cancelable: true }));
    });
    expect(expand.getAttribute("aria-label")).toBe("Expand diagram");
    expect(document.activeElement).toBe(expand);
    expect(mount.querySelector(".auto-test-workflow-source")?.hasAttribute("hidden")).toBe(false);
    expect(mount.querySelector("textarea")?.value).toBe(edited);
    expect(save).not.toHaveBeenCalled();

    await act(async () => mount.querySelector("dialog")!.dispatchEvent(new KeyboardEvent("keydown", { key: "s", ctrlKey: true, bubbles: true, cancelable: true })));

    expect(save).toHaveBeenCalledWith("demo", edited, "initial-revision");
    expect(saveButton().disabled).toBe(true);
    expect(mount.textContent).toContain("Custom");
    const reset = vi.spyOn(dashboardApi, "resetAutoTestWorkflow").mockResolvedValue({ source: initial, revision: "default", saved: false });
    vi.spyOn(window, "confirm").mockReturnValue(true);
    await act(async () => mount.querySelector<HTMLButtonElement>(".auto-test-workflow-actions .button-secondary")!.click());
    expect(reset).toHaveBeenCalledWith("demo", "saved-revision");
    expect(mount.textContent).toContain("Restored default workflow");
    await render();
    await input(edited);
    await render();
    await act(async () => mount.querySelector("dialog")!.dispatchEvent(new KeyboardEvent("keydown", { key: "s", metaKey: true, bubbles: true, cancelable: true })));
    expect(save).toHaveBeenCalledTimes(2);
  } finally {
    await act(async () => root.unmount());
    mount.remove();
    localStorage.removeItem("lumon.locale");
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    vi.useRealTimers();
  }
});
