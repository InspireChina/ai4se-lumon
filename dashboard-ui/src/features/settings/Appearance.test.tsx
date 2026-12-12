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
  localStorage.clear();
});

it.each([null, "unknown"])("defaults to violet for %s and restores the selected color on the next visit", async (saved) => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  if (saved) localStorage.setItem("lumon.accent", saved);
  const container = document.createElement("div");
  const root = createRoot(container);
  const selected = () => container.querySelector<HTMLInputElement>('input[name="accent"]:checked')?.value;
  const color = () => document.documentElement.style.getPropertyValue("--accent");
  try {
    await act(async () => root.render(<Preferences />));
    expect(container.querySelectorAll('input[type="radio"]')).toHaveLength(6);
    expect(selected()).toBe("violet");
    expect(color()).toBe("#7945bd");
    const initial = color();
    await act(async () => container.querySelector<HTMLInputElement>('[value="teal"]')!.click());
    expect(selected()).toBe("teal");
    expect(color()).not.toBe(initial);
    expect(localStorage.getItem("lumon.accent")).toBe("teal");
    await act(async () => root.render(<Preferences key="new" />));
    expect(selected()).toBe("teal");
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new Error("Storage unavailable"); });
    await act(async () => container.querySelector<HTMLInputElement>('[value="rose"]')!.click());
    expect(selected()).toBe("rose");
  } finally {
    await act(async () => root.unmount());
  }
});
