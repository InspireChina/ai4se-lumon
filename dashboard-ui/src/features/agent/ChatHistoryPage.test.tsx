import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, expect, it, vi } from "vitest";
import { ApiError, dashboardApi } from "../../app/api";
import { I18nProvider, LanguagePicker } from "../../shared/i18n";
import type { ChatInteraction, ChatInteractionDetail, ChatInteractionPage } from "../../shared/types";
import { ChatHistoryPage } from "./ChatHistoryPage";

const direct: ChatInteraction = {
  run_id: "direct-run", chat_id: "direct-chat", chat_type: "p2p", sender_id: "ou_12345678901234567890abcd",
  chat_name: null, sender_name: "Xiaobin Zheng",
  started_at: "2026-09-30T04:00:00Z", input_preview: "Review the change",
  output_preview: "Done. ![image](https://example.com/private-image.png)", status: "succeeded", duration_seconds: 733,
  trace_url: null,
};
const group: ChatInteraction = {
  ...direct, run_id: "group-run", chat_id: "group-chat", chat_type: "group", sender_id: "user-two", chat_name: "MBPass Engineering", sender_name: null,
  output_preview: "", status: "running", duration_seconds: null,
};

afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); localStorage.removeItem("lumon.locale"); });

it("offers one manual resend in the expanded failed reply and updates the same row", async () => {
  const item = { ...direct, reply_status: "failed" } as const;
  const detail = { run_id: direct.run_id, input_text: direct.input_preview, output_text: "Full reply", reply_status: "failed" } as const;
  vi.spyOn(dashboardApi, "listConversations").mockResolvedValue({ items: [item], total: 1 });
  vi.spyOn(dashboardApi, "getConversation").mockResolvedValue(detail);
  let finish!: (result: ChatInteractionDetail) => void;
  const resend = vi.spyOn(dashboardApi, "resendReply").mockReturnValue(new Promise((resolve) => { finish = resolve; }));
  const container = document.createElement("div");
  const root = createRoot(container);
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  localStorage.setItem("lumon.locale", "en");
  try {
    await act(async () => root.render(<I18nProvider><ChatHistoryPage workspaceId="one" /></I18nProvider>));
    expect(container.querySelector("td.chat-status")?.textContent).toBe("Reply failed");
    await act(async () => container.querySelector<HTMLButtonElement>(".chat-toggle")!.click());
    expect(container.querySelector(".chat-output")?.textContent).toContain("Full reply");
    expect(container.querySelector(".chat-delivery")?.textContent).toContain("Completed");
    const button = container.querySelector<HTMLButtonElement>(".chat-detail button")!;
    expect(button.textContent).toBe("Resend reply");
    expect(resend).not.toHaveBeenCalled();
    await act(async () => button.click());
    expect(button.disabled).toBe(true);
    await act(async () => button.click());
    expect(resend).toHaveBeenCalledTimes(1);
    expect(resend).toHaveBeenCalledWith("one", direct.run_id);
    await act(async () => finish({ ...detail, reply_status: "sent" }));
    expect(container.querySelector("td.chat-status")?.textContent).toBe("Completed");
    expect(container.querySelector(".chat-detail [role=status]")?.textContent).toBe("Reply sent");
    expect(container.querySelector(".chat-detail button")).toBeNull();
  } finally {
    await act(async () => root.unmount());
  }
});

it("distinguishes execution and delivery failures and prevents replay on an uncertain outcome", async () => {
  const items: ChatInteraction[] = [
    { ...direct, status: "failed", reply_status: "failed" },
    { ...group, status: "succeeded", reply_status: "unknown" },
    { ...group, run_id: "agent-failed", status: "failed", reply_status: "sent" },
  ];
  vi.spyOn(dashboardApi, "listConversations").mockResolvedValue({ items, total: 3 });
  vi.spyOn(dashboardApi, "getConversation").mockImplementation(async (_, id) => ({
    run_id: id, output_text: "Saved response", input_text: "Question", reply_status: items.find((item) => item.run_id === id)?.reply_status,
  }));
  const resend = vi.spyOn(dashboardApi, "resendReply").mockRejectedValue(new Error("Disconnected"));
  const container = document.createElement("div");
  const root = createRoot(container);
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  localStorage.setItem("lumon.locale", "en");
  try {
    await act(async () => root.render(<I18nProvider><ChatHistoryPage workspaceId="one" /></I18nProvider>));
    expect(Array.from(container.querySelectorAll("td.chat-status"), (cell) => cell.textContent))
      .toEqual(["FailedReply failed", "Delivery unknown", "Failed"]);
    await act(async () => container.querySelectorAll<HTMLButtonElement>(".chat-toggle").forEach((button) => button.click()));
    expect(container.querySelectorAll(".chat-detail button")).toHaveLength(1);
    await act(async () => container.querySelector<HTMLButtonElement>(".chat-detail button")!.click());
    expect(resend).toHaveBeenCalledTimes(1);
    expect(container.textContent).toContain("Could not confirm delivery");
    expect(container.querySelector(".chat-detail button")).toBeNull();
  } finally {
    await act(async () => root.unmount());
  }
});

it("pairs each question and reply with the sender and source, keeping full messages unloaded", async () => {
  const list = vi.spyOn(dashboardApi, "listConversations").mockResolvedValue({ items: [direct, group], total: 22 });
  const detail = vi.spyOn(dashboardApi, "getConversation");
  const container = document.createElement("div");
  const root = createRoot(container);
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  localStorage.setItem("lumon.locale", "en");
  try {
    await act(async () => root.render(<I18nProvider><LanguagePicker /><ChatHistoryPage workspaceId="workspace-one" /></I18nProvider>));
    expect(list).toHaveBeenLastCalledWith("workspace-one", "all", "", 0);
    expect(container.querySelectorAll("table")).toHaveLength(1);
    expect(Array.from(container.querySelectorAll("th[scope=col]"), (cell) => cell.textContent)).toEqual(["Started", "User", "Conversation", "Status", "Duration", "Langfuse"]);
    expect(container.querySelector(".chat-count")?.textContent).toBe("22");
    const rows = container.querySelectorAll("tbody tr");
    expect(rows).toHaveLength(2);
    expect(rows[0].querySelectorAll("time span")).toHaveLength(2);
    expect(rows[0].querySelector("time")?.dateTime).toBe(direct.started_at);
    expect(rows[0].querySelector(".chat-name")?.textContent).toBe(direct.sender_name);
    expect(rows[0].querySelector(".chat-name")?.getAttribute("title")).toBe(direct.sender_id);
    expect(rows[0].querySelector(".chat-source")?.textContent).toBe("Direct message");
    expect(rows[0].querySelector(".chat-question")?.textContent).toContain(direct.input_preview);
    expect(rows[0].querySelector(".chat-reply")?.textContent).toContain("Done.");
    expect(rows[0].querySelector(".chat-duration")?.textContent).toBe("12m 13s");
    expect(rows[1].querySelector(".chat-source")?.textContent).toBe(group.chat_name);
    expect(rows[1].querySelector(".chat-name")?.textContent).toBe(group.sender_id);
    expect(rows[1].querySelector(".chat-reply")).toBeNull();
    expect(rows[1].querySelector(".chat-duration")?.textContent).toBe("—");
    expect(container.textContent).not.toContain(direct.sender_id);
    expect(container.textContent).not.toContain(direct.chat_id);
    expect(container.textContent).not.toContain(group.chat_id);
    expect(container.textContent).not.toContain("private-image.png");
    expect(container.querySelectorAll("img, tbody a, .chat-detail")).toHaveLength(0);
    expect(container.querySelectorAll("tbody button[aria-expanded=false]")).toHaveLength(2);
    expect(detail).not.toHaveBeenCalled();
    expect(container.querySelector("h1")?.textContent).toBe("Agent");
    const requestsBeforeLocaleChange = list.mock.calls.length;
    await act(async () => {
      const language = container.querySelector<HTMLSelectElement>(".language-picker select")!;
      language.value = "zh-TW";
      language.dispatchEvent(new Event("change", { bubbles: true }));
    });
    expect(container.textContent).toContain("對話記錄");
    expect(list.mock.calls).toHaveLength(requestsBeforeLocaleChange);

    await act(async () => container.querySelectorAll<HTMLButtonElement>(".chat-pagination button")[1].click());
    expect(list).toHaveBeenLastCalledWith("workspace-one", "all", "", 20);
    list.mockResolvedValue({ items: [group], total: 1 });
    await act(async () => {
      const select = container.querySelector<HTMLSelectElement>("#chat-kind")!;
      select.value = "group";
      select.dispatchEvent(new Event("change", { bubbles: true }));
    });
    expect(list).toHaveBeenLastCalledWith("workspace-one", "group", "", 0);
    await act(async () => {
      const input = container.querySelector<HTMLInputElement>("#chat-search")!;
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, "user-two");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => container.querySelector("form")?.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })));
    expect(list).toHaveBeenLastCalledWith("workspace-one", "group", "user-two", 0);
    await act(async () => {
      const input = container.querySelector<HTMLInputElement>("#chat-search")!;
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, "");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    expect(list).toHaveBeenLastCalledWith("workspace-one", "group", "", 0);
  } finally {
    await act(async () => root.unmount());
  }
});

it.each([
  ["en", "View trace"], ["zh-CN", "查看链路"], ["zh-TW", "查看鏈路"],
])("links each recorded Langfuse trace in a new tab in %s", async (locale, label) => {
  const traceUrl = "https://jp.cloud.langfuse.com/project/project-one/traces/" + "a".repeat(32);
  const list = vi.spyOn(dashboardApi, "listConversations").mockResolvedValue({
    items: [{ ...direct, status: "timed_out", trace_url: traceUrl }, group], total: 2,
  });
  const detail = vi.spyOn(dashboardApi, "getConversation");
  const container = document.createElement("div");
  const root = createRoot(container);
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  localStorage.setItem("lumon.locale", locale);
  try {
    await act(async () => root.render(<I18nProvider><ChatHistoryPage workspaceId="workspace-one" /></I18nProvider>));
    const link = container.querySelector<HTMLAnchorElement>(".chat-trace-link")!;
    expect(link.textContent).toBe(label);
    expect(link.getAttribute("href")).toBe(traceUrl);
    expect(link.getAttribute("target")).toBe("_blank");
    expect(link.getAttribute("rel")).toBe("noopener noreferrer");
    expect(link.getAttribute("aria-label")).toContain(label);
    expect(link.getAttribute("download")).toBeNull();
    expect(container.querySelectorAll("tbody tr")[1].querySelector(".chat-trace")?.textContent).toBe("—");
    link.addEventListener("click", (event) => event.preventDefault());
    await act(async () => link.click());
    expect(container.querySelector(".chat-detail")).toBeNull();
    expect(detail).not.toHaveBeenCalled();
    expect(list).toHaveBeenCalledTimes(1);
  } finally {
    await act(async () => root.unmount());
  }
});

it.each(["javascript:alert(1)", "https://user:secret@example.com/trace", "/private/trace"])(
  "does not render unsafe trace URL %s", async (traceUrl) => {
    vi.spyOn(dashboardApi, "listConversations").mockResolvedValue({ items: [{ ...direct, trace_url: traceUrl }], total: 1 });
    const container = document.createElement("div");
    const root = createRoot(container);
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
    try {
      await act(async () => root.render(<I18nProvider><ChatHistoryPage workspaceId="workspace-one" /></I18nProvider>));
      expect(container.querySelector(".chat-trace-link")).toBeNull();
      expect(container.querySelector("tbody .chat-trace")?.textContent).toBe("—");
    } finally {
      await act(async () => root.unmount());
    }
  },
);

it("opens the entire conversation from the row and reuses the result when reopened by button", async () => {
  vi.spyOn(dashboardApi, "listConversations").mockResolvedValue({ items: [direct], total: 1 });
  let resolveDetail!: (detail: ChatInteractionDetail) => void;
  const detail = vi.spyOn(dashboardApi, "getConversation").mockReturnValue(new Promise((resolve) => { resolveDetail = resolve; }));
  const container = document.createElement("div");
  const root = createRoot(container);
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  localStorage.setItem("lumon.locale", "en");
  try {
    await act(async () => root.render(<I18nProvider><ChatHistoryPage workspaceId="workspace-one" /></I18nProvider>));
    const toggle = container.querySelector<HTMLButtonElement>(".chat-toggle")!;
    expect(toggle.getAttribute("aria-label")).toContain("Expand conversation");
    await act(async () => container.querySelector<HTMLElement>(".chat-question")!.click());
    expect(toggle.getAttribute("aria-expanded")).toBe("true");
    expect(container.querySelector('[role="status"]')?.textContent).toBe("Loading full message…");
    expect(detail).toHaveBeenCalledExactlyOnceWith("workspace-one", direct.run_id);
    const input = "Original question\n".repeat(30) + "FULL INPUT END";
    const output = "**Complete**\n\n1. `Ready`\n2. FULL OUTPUT END\n\n![private](https://example.com/private.png)<script>alert(1)</script>";
    await act(async () => resolveDetail({ run_id: direct.run_id, input_text: input, output_text: output }));
    expect(container.querySelectorAll(".chat-detail")).toHaveLength(1);
    expect(container.querySelector<HTMLTableCellElement>(".chat-detail > td")?.colSpan).toBe(7);
    expect(container.querySelector(".chat-identity")?.textContent).toContain(direct.sender_id);
    expect(container.querySelector(".chat-input")?.textContent).toBe(input);
    expect(container.querySelector(".chat-output strong")?.textContent).toBe("Complete");
    expect(container.querySelector(".chat-output")?.textContent).toContain("FULL OUTPUT END");
    expect(container.querySelectorAll("img, script")).toHaveLength(0);
    expect(toggle.getAttribute("aria-controls")).toBe(container.querySelector(".chat-detail")!.id);
    expect(toggle.getAttribute("aria-label")).toContain("Collapse conversation");
    await act(async () => toggle.click());
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    expect(container.querySelector(".chat-detail")).toBeNull();
    expect(container.textContent).not.toContain("FULL OUTPUT END");
    expect(container.textContent).not.toContain("FULL INPUT END");
    expect(container.textContent).toContain(direct.input_preview);
    await act(async () => toggle.click());
    expect(detail).toHaveBeenCalledTimes(1);
    expect(container.querySelector(".chat-output")?.textContent).toContain("FULL OUTPUT END");
  } finally {
    await act(async () => root.unmount());
  }
});

it("keeps previews after a failed detail read and ignores details from a previous Workspace", async () => {
  vi.spyOn(dashboardApi, "listConversations").mockResolvedValue({ items: [direct], total: 1 });
  let resolveDetail!: (detail: ChatInteractionDetail) => void;
  const detail = vi.spyOn(dashboardApi, "getConversation")
    .mockRejectedValueOnce(new ApiError(404, "Not found"))
    .mockReturnValueOnce(new Promise((resolve) => { resolveDetail = resolve; }));
  const container = document.createElement("div");
  const root = createRoot(container);
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  localStorage.setItem("lumon.locale", "en");
  try {
    await act(async () => root.render(<I18nProvider><ChatHistoryPage workspaceId="workspace-one" /></I18nProvider>));
    const toggle = container.querySelector<HTMLButtonElement>(".chat-toggle")!;
    await act(async () => toggle.click());
    expect(container.querySelector('[role="alert"]')?.textContent).toContain("Could not load the message");
    expect(container.querySelector(".chat-question")?.textContent).toContain(direct.input_preview);
    await act(async () => toggle.click());
    await act(async () => toggle.click());
    expect(detail).toHaveBeenCalledTimes(2);
    expect(container.querySelector(".chat-detail [role=status]")).not.toBeNull();
    expect(container.querySelector('[role="alert"]')).toBeNull();
    await act(async () => root.render(<I18nProvider><ChatHistoryPage workspaceId="workspace-two" /></I18nProvider>));
    await act(async () => resolveDetail({ run_id: direct.run_id, input_text: "STALE PRIVATE INPUT", output_text: "STALE PRIVATE OUTPUT" }));
    expect(container.textContent).not.toContain("STALE PRIVATE");
    expect(container.querySelector(".chat-detail")).toBeNull();
  } finally {
    await act(async () => root.unmount());
  }
});

it("keeps Feishu context and formatted Markdown in the detail without loading remote images or HTML", async () => {
  const input = "<feishu-quoted-message>\nOld message\n</feishu-quoted-message>\n\n<feishu-shared-context>\n&lt;shared file>\n</feishu-shared-context>\n\nWhat changed?";
  const output = '**Result**: `Ready`\n\n1. First check\n2. Second check\n\n[Report](https://example.com/report) [unsafe](javascript:alert) [relative](/api/private) [credential](https://user:password@example.com)\n\n![private](https://example.com/image.png)\n<script>alert(1)</script>';
  const table = "\n\n| Stage | Status |\n|---|---|\n| Build | OK |";
  vi.spyOn(dashboardApi, "listConversations").mockResolvedValue({
    items: [{ ...direct, input_preview: input, output_preview: output, sender_name: null, duration_seconds: 5 }], total: 1,
  });
  vi.spyOn(dashboardApi, "getConversation").mockResolvedValue({
    run_id: direct.run_id, input_text: input, output_text: output + table,
  });
  const container = document.createElement("div");
  const root = createRoot(container);
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  try {
    await act(async () => root.render(<I18nProvider><ChatHistoryPage workspaceId="workspace-one" /></I18nProvider>));
    expect(container.querySelector(".chat-name")?.textContent).toBe("ou_123…abcd");
    expect(container.querySelector("td.chat-duration")?.textContent).toBe("5s");
    const preview = container.querySelector(".chat-preview")!;
    expect(preview.textContent).toContain("What changed?");
    expect(preview.textContent).toContain("Result: Ready");
    expect(preview.textContent).not.toMatch(/feishu-|Old message|shared file|First check|\*\*/);
    expect(preview.querySelector("strong, code, a, table, script, img")).toBeNull();
    await act(async () => container.querySelector<HTMLButtonElement>(".chat-toggle")!.click());
    expect(Array.from(container.querySelectorAll(".chat-input blockquote"), node => node.textContent)).toEqual(["Old message", "<shared file>"]);
    expect(container.querySelector(".chat-input")?.textContent).not.toContain("feishu-");
    const cell = container.querySelector(".chat-output")!;
    expect(cell.querySelector("table tbody td")?.textContent).toBe("Build");
    expect(cell.querySelector("strong")?.textContent).toBe("Result");
    expect(cell.querySelector("code")?.textContent).toBe("Ready");
    expect(cell.querySelectorAll("ol li")).toHaveLength(2);
    expect(cell.querySelectorAll("a")).toHaveLength(1);
    expect(cell.querySelector("a")?.getAttribute("target")).toBe("_blank");
    expect(cell.querySelector("a")?.getAttribute("rel")).toBe("noopener noreferrer");
    expect(cell.querySelectorAll("script, img, iframe")).toHaveLength(0);
    expect(cell.textContent).not.toContain("**Result**");
  } finally {
    await act(async () => root.unmount());
  }
});

it("ignores stale Workspace results, clears old rows and handles empty or failed reads", async () => {
  let resolveFirst!: (value: ChatInteractionPage) => void;
  const first = new Promise<ChatInteractionPage>((resolve) => { resolveFirst = resolve; });
  const list = vi.spyOn(dashboardApi, "listConversations").mockImplementation(async (workspaceId) => (
    workspaceId === "workspace-one" ? first : { items: [group], total: 1 }
  ));
  const container = document.createElement("div");
  const root = createRoot(container);
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  localStorage.setItem("lumon.locale", "en");
  try {
    await act(async () => root.render(<I18nProvider><ChatHistoryPage workspaceId="workspace-one" /></I18nProvider>));
    await act(async () => root.render(<I18nProvider><ChatHistoryPage workspaceId="workspace-two" /></I18nProvider>));
    await act(async () => resolveFirst({ items: [{ ...direct, input_preview: "STALE PRIVATE MESSAGE" }], total: 1 }));
    expect(container.textContent).toContain("MBPass Engineering");
    expect(container.textContent).not.toContain("STALE PRIVATE MESSAGE");
    list.mockRejectedValue(new ApiError(500, "Cannot read local Agent chat history."));
    await act(async () => container.querySelector<HTMLButtonElement>(".page-heading button")?.click());
    expect(container.querySelector("[role=alert]")?.textContent).toBe("Cannot read local Agent chat history.");
    expect(container.querySelectorAll("tbody tr")).toHaveLength(0);
    list.mockResolvedValue({ items: [], total: 0 });
    await act(async () => container.querySelector<HTMLButtonElement>(".page-heading button")?.click());
    expect(container.textContent).toContain("No matching conversations.");
  } finally {
    await act(async () => root.unmount());
  }
});
