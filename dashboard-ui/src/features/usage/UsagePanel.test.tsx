import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { dashboardApi } from "../../app/api";
import { I18nProvider } from "../../shared/i18n";
import { groupBy, rangeFor, summarize, timeline, type UsagePage, type UsageRecord } from "./metrics";
import { UsagePanel } from "./UsagePanel";

const sample: UsageRecord = {
  workspace_id: "one", run_id: "q1", feature: "agent", flow_id: null, issue_key: null,
  started_at: "2026-12-10T11:00:00Z", duration_ms: 130000, status: "succeeded", effort: "xhigh",
  turns: [{
    model: "alpha", tokens: { input: 1000, cached: 900, output: 200, reasoning: 75, cache_write: 0 },
    usd: 0.023, credits: 0.45, active_ms: 2000,
  }],
};
const second: UsageRecord = {
  ...sample, feature: "workflow", flow_id: "daily-review", workspace_id: "two", run_id: "r2",
  status: "failed", started_at: "2026-12-11T11:00:00Z",
  turns: [{ ...sample.turns[0], model: "beta", active_ms: 8000, usd: null, credits: null }],
};
const page: UsagePage = { workspaces: { one: "Demo", two: "Demo 2" }, records: [sample, second], before: null };
let container: HTMLDivElement;
let root: ReturnType<typeof createRoot>;
const button = (query: string) => container.querySelector<HTMLButtonElement>(query)!;
const change = async (label: string, value: string) => {
  const field = container.querySelector<HTMLSelectElement>('[aria-label="' + label + '"]')!;
  await act(async () => { field.value = value; field.dispatchEvent(new Event("change", { bubbles: true })); });
};
const render = () => act(async () => root.render(<I18nProvider>
  <UsagePanel workspaceId="one" refreshToken={{}} />
</I18nProvider>));

beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  localStorage.setItem("lumon.locale", "en");
  container = document.createElement("div");
  root = createRoot(container);
});

afterEach(async () => {
  await act(async () => root.unmount());
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  localStorage.removeItem("lumon.locale");
});

it("counts cached and reasoning as subsets, weights speed by active time and preserves missing prices", () => {
  expect(summarize(page.records)).toMatchObject({
    runs: 2, tokens: 2400, cached: 1800, reasoning: 150, speed: 40, usd: 0.023, quotedUsd: 1,
  });
  expect(summarize([second]).usd).toBeNull();
  const missing = { ...second, turns: [{ ...second.turns[0], tokens: null }] };
  expect(summarize([missing])).toMatchObject({ tokens: null, speed: null, measured: 0, usd: null });
  const twoModels = { ...sample, turns: [...sample.turns, ...second.turns] };
  const split = groupBy({ ...page, records: [twoModels] }, "model");
  expect(split.map(row => row.totals.tokens)).toEqual([1200, 1200]);
  expect(summarize([twoModels]).runs).toBe(1);
  expect(groupBy(page, "workspace").map(row => row.label)).toEqual(["Demo", "Demo 2"]);
});

it("uses local calendar days, disallows inverted or excessive ranges and includes a full end date", () => {
  expect(rangeFor("2026-03-02", "2026-03-01")).toBeNull();
  expect(rangeFor("2020-01-01", "2023-01-01")).toBeNull();
  expect(rangeFor("", "2026-03-01")).toBeNull();
  const range = rangeFor("2026-12-10", "2026-12-11")!;
  const lastMinute = { ...sample, started_at: new Date(2026, 11, 11, 23, 59).toISOString() };
  expect(timeline([lastMinute], range).map(bucket => bucket.totals.runs)).toEqual([0, 1]);
});

it("shortens large token totals in the usage drawer and keeps exact counts available", async () => {
  const run = {
    ...sample, turns: [{
      ...sample.turns[0], tokens: { input: 14_456_045, cached: 900, output: 200, reasoning: 75, cache_write: 0 },
    }],
  };
  vi.spyOn(dashboardApi, "getUsage").mockResolvedValue({ ...page, records: [run] });
  await render();
  await act(async () => button("button.usage-group").click());

  const entry = button(".usage-entry-toggle");
  expect(entry.textContent).toContain("14.46M tokens");
  expect(entry.querySelector('[title="14,456,245 tokens"]')).not.toBeNull();
  expect(container.querySelector(".usage-drawer header")?.textContent).toContain("14.46M tokens");
  expect(container.querySelector(".usage-entry-detail")?.textContent).toContain("14,456,045");
});

it("shows each execution's recorded models and reasoning effort before expansion", async () => {
  const multi = { ...sample, turns: [...sample.turns, ...second.turns, ...sample.turns] };
  const other = { ...second, effort: "medium" };
  vi.spyOn(dashboardApi, "getUsage").mockResolvedValue({ ...page, records: [multi, other] });
  const catalog = vi.spyOn(dashboardApi, "listAgentModels");
  await render();
  await act(async () => button(".usage-row-heading .usage-link").click());
  const entries = [...container.querySelectorAll<HTMLButtonElement>('.usage-entry-toggle[aria-expanded="false"]')];
  expect(entries).toHaveLength(2);
  const agent = entries.find(entry => entry.textContent?.includes("Agent"))!;
  const workflow = entries.find(entry => entry.textContent?.includes("daily-review"))!;
  expect(agent.querySelector('[title="Model"]')?.textContent).toBe("Model alpha, beta");
  expect(agent.querySelector('[title="Reasoning effort"]')?.textContent).toBe("Reasoning effort xhigh");
  expect(workflow.querySelector('[title="Model"]')?.textContent).toBe("Model beta");
  expect(workflow.querySelector('[title="Reasoning effort"]')?.textContent).toBe("Reasoning effort medium");
  expect(catalog).not.toHaveBeenCalled();
  await act(async () => agent.click());
  expect(agent.textContent).toContain("alpha, beta");
  expect(container.querySelectorAll(".usage-turns tbody tr")).toHaveLength(3);
});

it("uses localized labels and a dash for missing execution metadata", async () => {
  localStorage.setItem("lumon.locale", "zh-TW");
  const legacy = { ...sample, effort: "", turns: [{ ...sample.turns[0], model: " " }] };
  vi.spyOn(dashboardApi, "getUsage").mockResolvedValue({ ...page, records: [legacy] });
  await render();
  await act(async () => button("button.usage-group").click());
  const entry = button(".usage-entry-toggle");
  expect(entry.querySelector('[title="模型"]')?.textContent).toContain("—");
  expect(entry.querySelector('[title="思考等級"]')?.textContent).toContain("—");
});

it("opens one Agent reply on demand, without fetching chat text for totals", async () => {
  vi.spyOn(dashboardApi, "getUsage").mockResolvedValue(page);
  const chat = vi.spyOn(dashboardApi, "getConversation").mockResolvedValue({
    run_id: "q1", input_text: "Can we ship?", output_text: "All checks passed.",
  });
  await render();
  expect(container.querySelector(".usage-kpis")?.textContent).toContain("2,400");
  expect(container.textContent).toContain("Partial totals");
  expect(container.textContent).toContain("≥ $0.023");
  expect(container.textContent).toContain("50.0%");
  const agentRow = [...container.querySelectorAll<HTMLButtonElement>("button.usage-group")]
    .find(row => row.textContent?.includes("Agent"));
  expect(agentRow).toBeDefined();
  await act(async () => agentRow!.click());
  expect(button(".usage-entry-toggle").textContent).toContain("1,200 tokens");
  expect(container.querySelector("dialog")?.textContent).toContain("90.0%");
  expect(container.querySelector("dialog")?.textContent).toContain("xhigh");
  expect(chat).not.toHaveBeenCalled();
  await act(async () => button(".usage-entry-detail .usage-link").click());
  expect(chat).toHaveBeenCalledWith("one", "q1");
  expect(container.textContent).toContain("Can we ship?");
  expect(container.textContent).toContain("All checks passed.");
  await act(async () => button('[aria-label="Close"]').click());
  expect(container.querySelector("dialog")).toBeNull();
});

it("reads all pages, changes grouping and switches scope without retaining stale data", async () => {
  const api = vi.spyOn(dashboardApi, "getUsage")
    .mockResolvedValueOnce({ ...page, records: [second], before: 44 })
    .mockResolvedValueOnce({ ...page, records: [sample] })
    .mockResolvedValue({ ...page, records: [] });
  await render();
  expect(api.mock.calls[1][0].get("before")).toBe("44");
  expect(api.mock.calls[0][0].has("workspace_id")).toBe(false);
  await change("Group by", "workflow");
  expect(container.textContent).toContain("daily-review");
  await change("Cost unit", "credits");
  expect(container.textContent).toContain("0.45");
  await change("Scope", "current");
  expect(api.mock.lastCall?.[0].get("workspace_id")).toBe("one");
  expect(container.textContent).toContain("No usage recorded");
  expect(container.textContent).not.toContain("daily-review");
});

it("ignores a slow response after changing workspaces and recovers from API errors", async () => {
  let complete!: (value: UsagePage) => void;
  const slow = new Promise<UsagePage>(resolve => { complete = resolve; });
  const api = vi.spyOn(dashboardApi, "getUsage").mockReturnValueOnce(slow)
    .mockRejectedValueOnce(new Error("unavailable")).mockResolvedValue({ ...page, records: [] });
  await render();
  await change("Scope", "current");
  expect(api.mock.calls[0][1].aborted).toBe(true);
  await act(async () => complete(page));
  expect(container.textContent).toContain("Usage is unavailable");
  await act(async () => button(".usage-state button").click());
  expect(container.textContent).toContain("No usage recorded");
});
