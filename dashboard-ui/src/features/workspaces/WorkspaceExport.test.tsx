import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { dashboardApi } from "../../app/api";
import { I18nProvider, translate, type Locale } from "../../shared/i18n";
import { WorkspaceExportButton } from "./WorkspaceExport";

const endpoint = "/api/workspaces/sample/export";
const report = {
  safe: true, dry_run: true,
  create: ["README.md"], update: ["AGENTS.md"], remove: ["bin/stale"], unchanged: ["scripts/check"],
};
const post = vi.fn<typeof fetch>();
let root: Root;
let host: HTMLDivElement;

beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.stubGlobal("fetch", post);
  post.mockImplementation(async () => Response.json(report));
  host = document.body.appendChild(document.createElement("div"));
  root = createRoot(host);
});
afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  localStorage.removeItem("lumon.locale");
  post.mockReset();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

async function open(locale: Locale = "en"): Promise<HTMLButtonElement> {
  localStorage.setItem("lumon.locale", locale);
  await act(async () => root.render(<I18nProvider><WorkspaceExportButton workspaceId="sample" /></I18nProvider>));
  const button = host.querySelector<HTMLButtonElement>("button")!;
  expect(button.getAttribute("aria-haspopup")).toBe("dialog");
  expect(post).not.toHaveBeenCalled();
  await act(async () => button.click());
  return button;
}

function action(): HTMLButtonElement {
  return host.querySelector<HTMLButtonElement>("footer .button-primary")!;
}

async function input(id: string, text: string): Promise<void> {
  const field = host.querySelector<HTMLInputElement>("#" + id)!;
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(field, text);
    field.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

it.each(["en", "zh-CN", "zh-TW"] as const)("previews changes and returns focus on Escape (%s)", async (locale) => {
  const trigger = await open(locale);
  const dialog = host.querySelector<HTMLDialogElement>("dialog[open]")!;
  expect(trigger.textContent).toBe(translate(locale, "export.title"));
  expect(dialog.querySelector("#" + dialog.getAttribute("aria-labelledby"))?.textContent).toBe(trigger.textContent);
  expect(post).toHaveBeenCalledWith(endpoint + "/preview", expect.objectContaining({ method: "POST" }));
  expect(dialog.querySelector('[role="status"]')?.textContent).toBe(translate(locale, "export.safe"));
  for (const change of ["remove", "create", "update", "unchanged"] as const) {
    expect(dialog.querySelector("." + change)?.textContent).toBe(translate(locale, `export.${change}`));
    expect(dialog.textContent).toContain(report[change][0]);
  }
  expect(action().textContent).toBe(translate(locale, "export.download"));
  await act(async () => { dialog.dispatchEvent(new Event("cancel", { cancelable: true })); });
  expect(host.querySelector("dialog")).toBeNull();
  expect(document.activeElement).toBe(trigger);
});

it("invalidates stale plans, previews the chosen folder and writes only on request", async () => {
  await open();
  await input("export-folder", "/team");
  await input("export-exclude", "private， extra");
  expect(action().disabled).toBe(true);
  expect(host.querySelector("ul")).toBeNull();
  expect(action().textContent).toBe("Export to folder");
  await act(async () => host.querySelector<HTMLButtonElement>('button[type="submit"]')!.click());
  const payload = { output: "/team", exclude: ["private", "extra"] };
  expect(post).toHaveBeenLastCalledWith(endpoint + "/preview", expect.objectContaining({ body: JSON.stringify(payload) }));
  expect(action().disabled).toBe(false);
  post.mockResolvedValueOnce(Response.json({ ...report, dry_run: false }));
  await act(async () => action().click());
  expect(post).toHaveBeenLastCalledWith(endpoint, expect.objectContaining({ body: JSON.stringify(payload) }));
  expect(host.querySelector('[role="status"]')?.textContent).toBe("Exported to the destination folder");
  expect(action().disabled).toBe(true);
  vi.spyOn(dashboardApi, "selectWorkspaceFolder").mockResolvedValue({ path: "/another", cancelled: false });
  await act(async () => host.querySelector<HTMLButtonElement>('button[aria-label="Choose folder"]')!.click());
  expect(post).toHaveBeenLastCalledWith(endpoint + "/preview", expect.objectContaining({
    body: JSON.stringify({ ...payload, output: "/another" }),
  }));
});

it("keeps export disabled on safety failures, then rechecks after exclusions", async () => {
  const message = "bin/doctor: export blocked by personal home path.";
  post.mockResolvedValueOnce(Response.json({ error: { message } }, { status: 409 }));
  await open();
  expect(host.querySelector('[role="alert"]')?.textContent).toBe(message);
  expect(action().disabled).toBe(true);
  await input("export-exclude", "review");
  await act(async () => host.querySelector<HTMLButtonElement>('button[type="submit"]')!.click());
  expect(action().disabled).toBe(false);
  expect(host.querySelector('[role="alert"]')).toBeNull();
  post.mockResolvedValueOnce(Response.json({ error: { message } }, { status: 409 }));
  await act(async () => action().click());
  expect(host.querySelector('[role="alert"]')?.textContent).toBe(message);
  expect(action().disabled).toBe(true);
});

it("downloads the archive without a destination path and revokes the object URL", async () => {
  await open();
  const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  const revokeObjectURL = vi.fn();
  vi.stubGlobal("URL", { createObjectURL: () => "blob:example", revokeObjectURL });
  post.mockResolvedValueOnce(new Response("archive", { headers: { "Content-Type": "application/gzip" } }));
  vi.useFakeTimers();
  try {
    await act(async () => action().click());
    expect(post).toHaveBeenLastCalledWith(endpoint + "/archive", expect.objectContaining({ body: '{"exclude":[]}' }));
    expect(click.mock.instances[0]).toHaveProperty("download", "workspace.tar.gz");
    vi.runAllTimers();
    expect(revokeObjectURL).toHaveBeenCalledWith("blob:example");
  } finally {
    vi.useRealTimers();
  }
});
