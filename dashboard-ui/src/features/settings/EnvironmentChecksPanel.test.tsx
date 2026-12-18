import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { dashboardApi } from "../../app/api";
import { I18nProvider } from "../../shared/i18n";
import type { SetupReport } from "../../shared/types";
import { EnvironmentChecksPanel } from "./EnvironmentChecksPanel";

const ready: SetupReport = {
  checks: [{ name: "lark_cli", state: "ready", required: false, action: null, documentation_url: null }],
  ready: true, hosts: [], agent_configured: false,
};

beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  localStorage.setItem("lumon.locale", "en");
});
afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); localStorage.clear(); });

it("waits for General, keeps the result across tabs and prevents overlapping checks", async () => {
  let finish!: (report: SetupReport) => void;
  const inspect = vi.spyOn(dashboardApi, "getSetup")
    .mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }))
    .mockResolvedValue(ready);
  const container = document.createElement("div");
  const root = createRoot(container);
  const render = (visible: boolean) => act(async () => root.render(
    <I18nProvider><EnvironmentChecksPanel visible={visible} /></I18nProvider>,
  ));
  try {
    await render(false);
    expect(inspect).not.toHaveBeenCalled();
    await render(true);
    const button = container.querySelector("button")!;
    expect(button.disabled).toBe(true);
    expect(container.querySelector('[role="status"]')?.textContent).toContain("Checking dependencies");
    await act(async () => button.click());
    await render(false);
    await act(async () => finish({ ...ready, checks: [
      { ...ready.checks[0], state: "missing", action: "install lark", documentation_url: "https://example.test/docs" },
    ] }));
    await render(true);
    expect(inspect).toHaveBeenCalledTimes(1);
    expect(container.textContent).toContain("Lark CLI · Optional");
    expect(container.textContent).toContain("Not installed");
    expect(container.querySelector("code")?.textContent).toBe("install lark");
    const writeText = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal("navigator", { clipboard: { writeText } });
    const copyButton = container.querySelector<HTMLButtonElement>(".setup-command")!;
    await act(async () => copyButton.click());
    expect(writeText).toHaveBeenCalledExactlyOnceWith("install lark");
    expect(copyButton.title).toBe("Copied");
    expect(container.querySelector("a")?.href).toBe("https://example.test/docs");
    await act(async () => button.click());
    expect(inspect).toHaveBeenCalledTimes(2);
    expect(container.textContent).toContain("Ready");
    expect(container.querySelector(".setup-action")).toBeNull();
  } finally { await act(async () => root.unmount()); }
});

it("replaces stale results on failure and lets the user retry", async () => {
  vi.spyOn(dashboardApi, "getSetup").mockResolvedValueOnce(ready)
    .mockRejectedValueOnce(new Error("private diagnostic")).mockResolvedValue(ready);
  const container = document.createElement("div");
  const root = createRoot(container);
  try {
    await act(async () => root.render(<I18nProvider><EnvironmentChecksPanel visible /></I18nProvider>));
    const button = container.querySelector("button")!;
    await act(async () => button.click());
    expect(container.querySelector('[role="alert"]')?.textContent).toBe("Could not check dependencies. Try again.");
    expect(container.textContent).not.toContain("Ready");
    expect(button.disabled).toBe(false);
    await act(async () => button.click());
    expect(container.querySelector('[role="alert"]')).toBeNull();
    expect(container.textContent).toContain("Ready");
  } finally { await act(async () => root.unmount()); }
});
