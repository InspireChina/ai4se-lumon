import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, expect, it, vi } from "vitest";
import { useAccent } from "../features/settings/Appearance";
import { I18nProvider } from "../shared/i18n";
import { DashboardHeader } from "./DashboardHeader";

const changeWorkspace = vi.fn();

function Header({ selectedId }: { selectedId: string }) {
  return <DashboardHeader page="Settings" appearance={useAccent()} selectedId={selectedId}
    onChange={changeWorkspace} onAdd={vi.fn()}
    workspaces={[
      { workspace_id: "one", name: "One", path: "/one", registered_at: "", detail: "", health: "ready" },
      { workspace_id: "two", name: "Two", path: "/two", registered_at: "", detail: "", health: "missing" },
    ]} />;
}

async function mount(selectedId = "one") {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  localStorage.setItem("lumon.locale", "en");
  const container = document.body.appendChild(document.createElement("div"));
  const root = createRoot(container);
  await act(async () => root.render(<I18nProvider><Header selectedId={selectedId} /></I18nProvider>));
  return async () => {
    await act(async () => root.unmount());
    container.remove();
  };
}

afterEach(() => {
  localStorage.clear();
  document.documentElement.style.removeProperty("--accent");
  delete document.documentElement.dataset.accent;
  vi.clearAllMocks();
  vi.unstubAllGlobals();
});

function button(selector: string) {
  return document.querySelector<HTMLButtonElement>(selector)!;
}

async function key(key: string) {
  await act(async () => { document.activeElement?.dispatchEvent(new KeyboardEvent("keydown", { key, bubbles: true })); });
}

it("moves through the color grid and returns focus on selection or Escape", async () => {
  const unmount = await mount();
  try {
    const palette = button('[aria-label="Primary color"]');
    palette.focus();
    await key("ArrowDown");
    expect(document.activeElement).toBe(button('[value="orange"]'));
    expect(palette.getAttribute("aria-description")).toBe("Orange");
    await key("ArrowDown");
    expect(document.activeElement).toBe(button('[value="violet"]'));
    await key("ArrowDown");
    await key("ArrowRight");
    expect(document.activeElement).toBe(button('[value="teal"]'));
    await key("ArrowUp");
    await key("ArrowUp");
    expect(document.activeElement).toBe(button('[value="orange"]'));
    await key("Escape");
    expect(document.activeElement).toBe(palette);
    expect(document.querySelector('[role="menu"]')).toBeNull();
    await act(async () => palette.click());
    await act(async () => button('[value="graphite"]').click());
    expect(document.activeElement).toBe(palette);
    expect(palette.getAttribute("aria-description")).toBe("Graphite");
    expect(palette.getAttribute("aria-expanded")).toBe("false");
    expect(localStorage.getItem("lumon.accent")).toBe("graphite");
  } finally { await unmount(); }
});

it("shows workspace health, ignores the active workspace and switches language without switching workspace", async () => {
  const unmount = await mount();
  try {
    const workspace = button('[aria-label="Current workspace"]');
    await act(async () => workspace.click());
    expect(button('[value="two"]').querySelector("small")).not.toBeNull();
    await act(async () => button('[value="one"]').click());
    await act(async () => workspace.click());
    await act(async () => button('[aria-label="Interface language"]').click());
    expect(document.querySelectorAll('[role="menu"]')).toHaveLength(1);
    expect(document.querySelectorAll('[role="menuitemradio"]')).toHaveLength(3);
    await key("End");
    expect(document.activeElement).toBe(button('button[lang="zh-TW"]'));
    await act(async () => button('button[lang="zh-TW"]').click());
    expect(localStorage.getItem("lumon.locale")).toBe("zh-TW");
    expect(button('[aria-label="主色"]')).toBeTruthy();
    expect(changeWorkspace).not.toHaveBeenCalled();
    await act(async () => workspace.click());
    await act(async () => { document.body.dispatchEvent(new Event("pointerdown", { bubbles: true })); });
    expect(document.querySelector('[role="menu"]')).toBeNull();
  } finally { await unmount(); }
});

it("keeps the current workspace warning visible and closes its menu on Tab", async () => {
  const unmount = await mount("two");
  try {
    const workspace = button('[aria-label="Current workspace"]');
    expect(document.querySelector(".topbar-page span")?.textContent).toBe("Two · needs review");
    expect(workspace.getAttribute("aria-description")).toBe("Two · needs review");
    await act(async () => workspace.click());
    expect(document.activeElement).toBe(button('[value="two"]'));
    await key("Tab");
    expect(workspace.getAttribute("aria-expanded")).toBe("false");
    expect(changeWorkspace).not.toHaveBeenCalled();
  } finally { await unmount(); }
});
