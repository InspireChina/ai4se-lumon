import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { dashboardApi } from "../../app/api";
import { I18nProvider } from "../../shared/i18n";
import type { AgentAccessEntry } from "../../shared/types";
import { AgentAccessPanel } from "./AgentAccessPanel";

const first: AgentAccessEntry = {
  kind: "user", name: "Alex", subject_id: "ou_first", status: "pending", last_seen: "2026-12-15T11:20:00Z",
};
const group: AgentAccessEntry = { ...first, kind: "group", name: null, subject_id: "oc_team" };

beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  localStorage.setItem("lumon.locale", "en");
  vi.spyOn(dashboardApi, "getAgentAccess").mockResolvedValue({ app_id: "app", entries: [first, group] });
  vi.spyOn(dashboardApi, "setAgentAccess").mockResolvedValue();
});
afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); localStorage.clear(); });

async function mount() {
  const container = document.createElement("div");
  const root = createRoot(container);
  await act(async () => root.render(<I18nProvider><AgentAccessPanel appId="app" /></I18nProvider>));
  const click = async (label: string) => {
    const button = Array.from(container.querySelectorAll("button")).find((item) => item.textContent?.trim().startsWith(label));
    expect(button).toBeDefined();
    await act(async () => button!.click());
  };
  return { container, click, close: () => act(() => root.unmount()) };
}

it("lets the first member be approved and revoked independently of groups", async () => {
  const { container, click, close } = await mount();
  try {
    expect(container.textContent).toContain("Alex");
    expect(container.textContent).toContain("oc_team");
    await click("Allow");
    expect(dashboardApi.setAgentAccess).toHaveBeenCalledWith("app", first, "allowed");
    expect(container.textContent).not.toContain("Alex");
    await click("Ignore");
    expect(dashboardApi.setAgentAccess).toHaveBeenCalledWith("app", group, "ignored");
    await click("Restore");
    await click("Members");
    expect(container.textContent).toContain("Alex");
    expect(container.textContent).not.toContain("oc_team");
    await click("Revoke");
    await click("Pending");
    expect(container.querySelectorAll("li")).toHaveLength(2);
  } finally { await close(); }
});

it("shows incoming requests on refresh and keeps failed approvals pending", async () => {
  vi.mocked(dashboardApi.getAgentAccess).mockResolvedValueOnce({ app_id: "app", entries: [] });
  vi.mocked(dashboardApi.setAgentAccess).mockRejectedValueOnce(new Error("stale"));
  const { container, click, close } = await mount();
  try {
    expect(container.textContent).toContain("Message the bot");
    await click("Refresh");
    await click("Allow");
    expect(container.querySelector('[role="alert"]')).toBeTruthy();
    expect(container.textContent).toContain("Alex");
  } finally { await close(); }
});
