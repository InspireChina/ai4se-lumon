import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, expect, it, vi } from "vitest";
import { I18nProvider } from "../../shared/i18n";
import { Appearance, useAccent } from "./Appearance";

function Preferences() {
  const appearance = useAccent();
  return <I18nProvider><Appearance {...appearance} /></I18nProvider>;
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  document.documentElement.style.removeProperty("--accent");
  delete document.documentElement.dataset.accent;
  localStorage.clear();
});

it.each([null, "unknown"])("defaults to orange for %s and restores the selected color on the next visit", async (saved) => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  if (saved) localStorage.setItem("lumon.accent", saved);
  const container = document.createElement("div");
  const root = createRoot(container);
  const selected = () => container.querySelector<HTMLButtonElement>('button[aria-checked="true"]')?.value;
  const color = () => document.documentElement.style.getPropertyValue("--accent");
  try {
    await act(async () => root.render(<Preferences />));
    expect(container.querySelectorAll('[role="menuitemradio"]')).toHaveLength(7);
    expect(selected()).toBe("orange");
    expect(color()).toBe("#f87f2e");
    expect(document.documentElement.dataset.accent).toBe("orange");
    const initial = color();
    await act(async () => container.querySelector<HTMLButtonElement>('[value="teal"]')!.click());
    expect(selected()).toBe("teal");
    expect(color()).not.toBe(initial);
    expect(localStorage.getItem("lumon.accent")).toBe("teal");
    await act(async () => root.render(<Preferences key="new" />));
    expect(selected()).toBe("teal");
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new Error("Storage unavailable"); });
    await act(async () => container.querySelector<HTMLButtonElement>('[value="rose"]')!.click());
    expect(selected()).toBe("rose");
  } finally {
    await act(async () => root.unmount());
  }
});

it("preserves a saved violet choice and lets the user return to orange", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  localStorage.setItem("lumon.accent", "violet");
  const container = document.createElement("div");
  const root = createRoot(container);
  try {
    await act(async () => root.render(<Preferences />));
    expect(document.documentElement.dataset.accent).toBe("violet");
    expect(document.documentElement.style.getPropertyValue("--accent")).toBe("#7945bd");
    await act(async () => container.querySelector<HTMLButtonElement>('[value="orange"]')!.click());
    expect(localStorage.getItem("lumon.accent")).toBe("orange");
    expect(document.documentElement.style.getPropertyValue("--accent")).toBe("#f87f2e");
  } finally {
    await act(async () => root.unmount());
  }
});
