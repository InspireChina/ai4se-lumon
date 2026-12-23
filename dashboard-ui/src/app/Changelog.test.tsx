import { readFileSync } from "node:fs";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { I18nProvider } from "../shared/i18n";
import { Changelog } from "./Changelog";
import { changelog } from "./changelogEntries";

it("covers the packaged version and lists each series once, newest first", () => {
  const source = readFileSync("../src/lumon/version.py", "utf8");
  const current = source.match(/__version__ = "(\d+\.\d+)\./)?.[1];
  const versions = changelog.map(entry => entry.version);
  expect(versions[0]).toBe(current);
  expect(versions).toEqual([...new Set(versions)].sort((a, b) => b.localeCompare(a, "en", { numeric: true })));
  for (const entry of changelog) {
    expect(entry.version).toMatch(/^\d+\.\d+$/);
    expect(entry.highlights.length).toBeGreaterThan(0);
    for (const item of entry.highlights) {
      for (const text of Object.values(item)) expect(text.trim()).not.toMatch(/[。.]$/);
    }
  }
});

it.each([
  ["zh-TW", "更新日誌", "共用工作區的 Jira 設定"],
  ["zh-CN", "更新日志", "共用工作区的 Jira 设置"],
  ["en", "Changelog", "share Jira settings"],
])("opens the localized series, jumps to another version and closes in %s", async (locale, title, highlight) => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  localStorage.setItem("lumon.locale", locale);
  const host = document.body.appendChild(document.createElement("div"));
  const root = createRoot(host);
  const prototype = HTMLDialogElement.prototype;
  const original = Object.getOwnPropertyDescriptor(prototype, "showModal");
  Object.defineProperty(prototype, "showModal", {
    configurable: true, value(this: HTMLDialogElement) { this.open = true; },
  });
  try {
    await act(async () => root.render(<I18nProvider><Changelog version="2.2.10" /></I18nProvider>));
    const trigger = host.querySelector("button")!;
    expect(trigger.title).toBe(title);
    expect(trigger.getAttribute("aria-label")).toBe(`${title} · v2.2.10`);
    expect(trigger.getAttribute("aria-haspopup")).toBe("dialog");
    expect(trigger.querySelector(".sidebar-version-number")?.textContent).toBe("v2.2.10");
    expect(trigger.querySelector(".sidebar-version-label")?.textContent).toBe(title);
    await act(async () => trigger.click());
    const dialog = document.querySelector<HTMLDialogElement>("dialog[open]")!;
    expect(dialog.textContent).not.toContain("2.2.10");
    expect(dialog.querySelector("dl")).toBeNull();
    expect(dialog.querySelectorAll("section > ul")).toHaveLength(changelog.length);
    expect(dialog.querySelectorAll("li")).toHaveLength(changelog.flatMap(series => series.highlights).length);
    expect(dialog.querySelector('[aria-current]')?.closest("section")?.textContent).toContain(highlight);
    const select = dialog.querySelector("select")!;
    const target = document.getElementById("series-2.1")!;
    target.scrollIntoView = vi.fn();
    await act(async () => {
      select.value = "2.1";
      select.dispatchEvent(new Event("change", { bubbles: true }));
    });
    expect(document.activeElement).toBe(target);
    expect(target.scrollIntoView).toHaveBeenCalledOnce();
    await act(async () => { dialog.dispatchEvent(new Event("close")); });
    expect(document.querySelector("dialog")).toBeNull();
  } finally {
    await act(async () => root.unmount());
    host.remove();
    if (original) Object.defineProperty(prototype, "showModal", original);
    else Reflect.deleteProperty(prototype, "showModal");
    vi.unstubAllGlobals();
    localStorage.removeItem("lumon.locale");
  }
});
