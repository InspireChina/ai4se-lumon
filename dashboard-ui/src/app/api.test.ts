import { afterEach, describe, expect, it, vi } from "vitest";
import { dashboardApi } from "./api";

describe("Dashboard API", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("lists and updates the target branch of one repository", async () => {
    const fetchMock = vi.fn()
      .mockResolvedValueOnce({ ok: true, text: async () => '["main","release"]' })
      .mockResolvedValueOnce({ ok: true, text: async () => '{"repositories_version":"next"}' });
    vi.stubGlobal("fetch", fetchMock);
    await expect(dashboardApi.repositoryBranches("workspace", "app & api")).resolves.toEqual(["main", "release"]);
    expect(fetchMock).toHaveBeenNthCalledWith(1, "/api/workspaces/workspace/repositories/app%20%26%20api/branches", {
      cache: "no-store", headers: { Accept: "application/json" },
    });
    await expect(dashboardApi.updateRepositoryBranch("workspace", "app & api", "version", "release/next")).resolves.toEqual({ repositories_version: "next" });
    expect(fetchMock).toHaveBeenNthCalledWith(2, "/api/workspaces/workspace/repositories/app%20%26%20api/branch", {
      method: "PUT", body: JSON.stringify({ expected_version: "version", branch: "release/next" }),
      headers: { Accept: "application/json", "Content-Type": "application/json" },
    });
  });

  it("requests the account repository list and supports later pages", async () => {
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, text: async () => "[]" });
    vi.stubGlobal("fetch", fetchMock);
    await dashboardApi.searchRepositories("team.ghe.com", "", 2);
    expect(fetchMock).toHaveBeenCalledWith("/api/repository-sources/search", {
      method: "POST", body: JSON.stringify({ host: "team.ghe.com", query: "", page: 2 }),
      headers: { Accept: "application/json", "Content-Type": "application/json" },
    });
  });

  it("returns the saved repository version for the next toggle", async () => {
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, text: async () => '{"repositories_version":"next-version"}' });
    vi.stubGlobal("fetch", fetchMock);
    const repositories = [{ name: "app", auto_scan: false, auto_delivery: true }];
    await expect(dashboardApi.updateRepositoryScopes("workspace", "version", repositories)).resolves.toEqual({ repositories_version: "next-version" });
    expect(fetchMock).toHaveBeenCalledWith("/api/workspaces/workspace/repositories/scope", {
      method: "PUT", body: JSON.stringify({ expected_version: "version", repositories }),
      headers: { Accept: "application/json", "Content-Type": "application/json" },
    });
  });

  it("can request Stories first without changing the default delivery history request", async () => {
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, text: async () => '{"runs":[],"polls":[]}' });
    vi.stubGlobal("fetch", fetchMock);
    await dashboardApi.getDeliveryHistory("workspace", "runs");
    await dashboardApi.getDeliveryHistory("workspace");
    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([
      "/api/workspaces/workspace/deliveries?include_polls=false",
      "/api/workspaces/workspace/deliveries",
    ]);
  });

  it("deletes only the selected Workspace delivery history entry", async () => {
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, text: async () => "" });
    vi.stubGlobal("fetch", fetchMock);
    await dashboardApi.deleteDeliveryHistory("workspace-1", "run & one");
    expect(fetchMock).toHaveBeenCalledWith("/api/workspaces/workspace-1/deliveries/run%20%26%20one", {
      method: "DELETE", headers: { Accept: "application/json" },
    });
  });

  it("ignores only the selected occurrence in the selected Workspace", async () => {
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, text: async () => "[]" });
    vi.stubGlobal("fetch", fetchMock);
    await expect(dashboardApi.ignoreScanFinding("workspace-1", "scan & one", 2)).resolves.toEqual([]);
    expect(fetchMock).toHaveBeenCalledWith("/api/workspaces/workspace-1/scans/scan%20%26%20one/findings/2/ignore", {
      method: "POST", body: JSON.stringify({ ignored: true }), headers: { Accept: "application/json", "Content-Type": "application/json" },
    });
    await dashboardApi.ignoreScanFinding("workspace-1", "scan & one", 2, false);
    expect(fetchMock).toHaveBeenLastCalledWith("/api/workspaces/workspace-1/scans/scan%20%26%20one/findings/2/ignore", {
      method: "POST", body: JSON.stringify({ ignored: false }), headers: { Accept: "application/json", "Content-Type": "application/json" },
    });
    await dashboardApi.retryScanPublish("workspace-1", "scan & one");
    expect(fetchMock).toHaveBeenLastCalledWith("/api/workspaces/workspace-1/scans/scan%20%26%20one/retry-publish", {
      method: "POST", headers: { Accept: "application/json" },
    });
  });

  it("explicitly POSTs a manual run for the selected saved workflow", async () => {
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, text: async () => '{"status":"running","flow_id":"auto guard"}' });
    vi.stubGlobal("fetch", fetchMock);
    await expect(dashboardApi.runFlow("workspace-1", "auto guard")).resolves.toEqual({ status: "running", flow_id: "auto guard" });
    expect(fetchMock).toHaveBeenCalledWith("/api/workspaces/workspace-1/flows/auto%20guard/run", {
      method: "POST", headers: { Accept: "application/json" },
    });
  });

  it("requests a native Workspace folder selection", async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      text: async () => JSON.stringify({ path: "/Users/me/workspace", cancelled: false }),
    });
    vi.stubGlobal("fetch", fetchMock);

    await expect(dashboardApi.selectWorkspaceFolder()).resolves.toEqual({
      path: "/Users/me/workspace",
      cancelled: false,
    });
    expect(fetchMock).toHaveBeenCalledWith("/api/workspaces/select-folder", {
      method: "POST",
      headers: { Accept: "application/json" },
    });
  });

  it("only reads scoped execution summaries and encodes filters", async () => {
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, text: async () => "{}" });
    vi.stubGlobal("fetch", fetchMock);
    await dashboardApi.listConversations("workspace-1", "group", "user & one", 20);
    expect(fetchMock).toHaveBeenNthCalledWith(1, "/api/workspaces/workspace-1/conversations?kind=group&search=user+%26+one&offset=20&limit=20", { headers: { Accept: "application/json" } });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("loads one message pair on demand and encodes the execution ID", async () => {
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, text: async () => "{}" });
    vi.stubGlobal("fetch", fetchMock);
    await dashboardApi.getConversation("workspace-1", "run & one");
    expect(fetchMock).toHaveBeenCalledWith("/api/workspaces/workspace-1/conversations/run%20%26%20one", { headers: { Accept: "application/json" } });
  });

  it("requests a resend by run ID with no client-provided message or route", async () => {
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, text: async () => "{}" });
    vi.stubGlobal("fetch", fetchMock);
    await dashboardApi.resendReply("workspace-1", "run & one");
    expect(fetchMock).toHaveBeenCalledWith("/api/workspaces/workspace-1/conversations/run%20%26%20one/resend", {
      method: "POST", headers: { Accept: "application/json" },
    });
  });

  it("loads and saves global Agent settings", async () => {
    const fetchMock = vi.fn()
      .mockResolvedValueOnce({
        ok: true,
        text: async () => JSON.stringify({ enabled: false }),
      })
      .mockResolvedValueOnce({
        ok: true,
        text: async () => JSON.stringify({ enabled: true }),
      });
    vi.stubGlobal("fetch", fetchMock);

    await expect(dashboardApi.getAgentSettings()).resolves.toEqual({ enabled: false });
    await expect(
      dashboardApi.updateAgentSettings({
        enabled: true,
        default_workspace_id: null,
        agent_model: "gpt-5.6-luna",
        agent_reasoning_effort: "max",
        feishu_app_id: "cli_test",
        observability: {
          enabled: true,
          base_url: "https://cloud.langfuse.com",
          sample_rate: 1,
        },
      }),
    ).resolves.toEqual({ enabled: true });
    expect(fetchMock).toHaveBeenNthCalledWith(2, "/api/agent/settings", {
      method: "PUT",
      body: JSON.stringify({
        enabled: true,
        default_workspace_id: null,
        agent_model: "gpt-5.6-luna",
        agent_reasoning_effort: "max",
        feishu_app_id: "cli_test",
        observability: {
          enabled: true,
          base_url: "https://cloud.langfuse.com",
          sample_rate: 1,
        },
      }),
      headers: { Accept: "application/json", "Content-Type": "application/json" },
    });
  });

  it("refreshes the local model catalog without using a cached HTTP response", async () => {
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, text: async () => "[]" });
    vi.stubGlobal("fetch", fetchMock);
    await expect(dashboardApi.listAgentModels()).resolves.toEqual([]);
    expect(fetchMock).toHaveBeenCalledWith("/api/agent/models", {
      cache: "no-store", headers: { Accept: "application/json" },
    });
  });

  it("only reads CLI update status and explicitly bypasses the server cache on retry", async () => {
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, text: async () => "{}" });
    vi.stubGlobal("fetch", fetchMock);
    await dashboardApi.getCodexCliStatus();
    await dashboardApi.getCodexCliStatus(true);
    expect(fetchMock).toHaveBeenNthCalledWith(1, "/api/agent/codex-status", {
      cache: "no-store", headers: { Accept: "application/json" },
    });
    expect(fetchMock).toHaveBeenNthCalledWith(2, "/api/agent/codex-status?refresh=true", {
      cache: "no-store", headers: { Accept: "application/json" },
    });
  });

  it("uses the Workspace flow CRUD endpoints", async () => {
    const fetchMock = vi.fn()
      .mockResolvedValueOnce({ ok: true, text: async () => JSON.stringify([{ flow_id: "sample" }]) })
      .mockResolvedValueOnce({ ok: true, text: async () => JSON.stringify({ flow_id: "sample", content: "old" }) })
      .mockResolvedValueOnce({ ok: true, text: async () => JSON.stringify({ flow_id: "created", content: "new" }) })
      .mockResolvedValueOnce({ ok: true, text: async () => JSON.stringify({ flow_id: "created", content: "saved" }) })
      .mockResolvedValueOnce({ ok: true, text: async () => JSON.stringify({ flow_id: "created", schedule_enabled: true }) })
      .mockResolvedValueOnce({ ok: true, text: async () => "" });
    vi.stubGlobal("fetch", fetchMock);

    await dashboardApi.listFlows("workspace-1");
    await dashboardApi.getFlow("workspace-1", "sample");
    await dashboardApi.createFlow("workspace-1", "new");
    await dashboardApi.updateFlow("workspace-1", "created", "saved");
    await dashboardApi.updateFlowSchedule("workspace-1", "created", true, "0 8 * * 1-5");
    await dashboardApi.deleteFlow("workspace-1", "created");

    expect(fetchMock).toHaveBeenNthCalledWith(1, "/api/workspaces/workspace-1/flows", {
      headers: { Accept: "application/json" },
    });
    expect(fetchMock).toHaveBeenNthCalledWith(2, "/api/workspaces/workspace-1/flows/sample", {
      headers: { Accept: "application/json" },
    });
    expect(fetchMock).toHaveBeenNthCalledWith(3, "/api/workspaces/workspace-1/flows", {
      method: "POST",
      body: JSON.stringify({ content: "new" }),
      headers: { Accept: "application/json", "Content-Type": "application/json" },
    });
    expect(fetchMock).toHaveBeenNthCalledWith(
      4,
      "/api/workspaces/workspace-1/flows/created",
      {
        method: "PUT",
        body: JSON.stringify({ content: "saved" }),
        headers: { Accept: "application/json", "Content-Type": "application/json" },
      },
    );
    expect(fetchMock).toHaveBeenNthCalledWith(5, "/api/workspaces/workspace-1/flows/created/schedule", {
      method: "PUT",
      body: JSON.stringify({ enabled: true, schedule_expression: "0 8 * * 1-5" }),
      headers: { Accept: "application/json", "Content-Type": "application/json" },
    });
    expect(fetchMock).toHaveBeenNthCalledWith(6, "/api/workspaces/workspace-1/flows/created", {
      method: "DELETE",
      headers: { Accept: "application/json" },
    });
  });

  it("uses the Workspace capability CRUD endpoints", async () => {
    const fetchMock = vi.fn()
      .mockResolvedValueOnce({ ok: true, text: async () => JSON.stringify([{ capability_id: "sample" }]) })
      .mockResolvedValueOnce({ ok: true, text: async () => JSON.stringify({ capability_id: "sample", content: "old" }) })
      .mockResolvedValueOnce({ ok: true, text: async () => JSON.stringify({ capability_id: "created", content: "new" }) })
      .mockResolvedValueOnce({ ok: true, text: async () => JSON.stringify({ capability_id: "created", content: "saved" }) })
      .mockResolvedValueOnce({ ok: true, text: async () => "" });
    vi.stubGlobal("fetch", fetchMock);

    await dashboardApi.listCapabilities("workspace-1");
    await dashboardApi.getCapability("workspace-1", "sample");
    await dashboardApi.createCapability("workspace-1", "new");
    await dashboardApi.updateCapability("workspace-1", "created", "saved");
    await dashboardApi.deleteCapability("workspace-1", "created");

    expect(fetchMock).toHaveBeenNthCalledWith(1, "/api/workspaces/workspace-1/capabilities", {
      headers: { Accept: "application/json" },
    });
    expect(fetchMock).toHaveBeenNthCalledWith(2, "/api/workspaces/workspace-1/capabilities/sample", {
      headers: { Accept: "application/json" },
    });
    expect(fetchMock).toHaveBeenNthCalledWith(3, "/api/workspaces/workspace-1/capabilities", {
      method: "POST",
      body: JSON.stringify({ content: "new" }),
      headers: { Accept: "application/json", "Content-Type": "application/json" },
    });
    expect(fetchMock).toHaveBeenNthCalledWith(
      4,
      "/api/workspaces/workspace-1/capabilities/created",
      {
        method: "PUT",
        body: JSON.stringify({ content: "saved" }),
        headers: { Accept: "application/json", "Content-Type": "application/json" },
      },
    );
    expect(fetchMock).toHaveBeenNthCalledWith(5, "/api/workspaces/workspace-1/capabilities/created", {
      method: "DELETE",
      headers: { Accept: "application/json" },
    });
  });
});
