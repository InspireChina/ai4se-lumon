import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, expect, it, vi } from "vitest";
import { I18nProvider } from "../../shared/i18n";
import { AutoTestPlatforms } from "./AutoTestPlatforms";
import { newEnvironment } from "./PlatformEditor";

afterEach(() => vi.unstubAllGlobals());

it("opens task-specific dialogs and preserves existing environments when saving login profiles", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  const node = document.createElement("div");
  document.body.append(node);
  const root = createRoot(node);
  const dev = {
    ...newEnvironment("DEV", "development"),
    accounts: [{ name: "QA", username_variable: "LUMON_QA_DEV_USER", password_variable: "LUMON_QA_DEV_PASSWORD" }],
  };
  const environments = [dev, newEnvironment("UAT", "uat")];
  const mobileEnvironments = [newEnvironment("DEV", "development")];
  const onSave = vi.fn(async () => true);
  // jsdom implements the element but not its native modal methods.
  const proto = HTMLDialogElement.prototype;
  const original = Object.getOwnPropertyDescriptors(proto);
  Object.defineProperties(proto, {
    showModal: { configurable: true, value(this: HTMLDialogElement) { this.open = true; } },
    close: { configurable: true, value(this: HTMLDialogElement) { this.open = false; } },
  });
  try {
    await act(async () => root.render(<I18nProvider><AutoTestPlatforms profiles={[
      { name: "Portal", platform: "web", repository: "admin", environments },
      { name: "App", platform: "ios", repository: "mobile", environments: mobileEnvironments },
    ]} repositories={["admin","mobile"]} onSave={onSave} onDirtyChange={vi.fn()}/></I18nProvider>));
    const cards = node.querySelectorAll("article");
    expect(cards).toHaveLength(2);
    for (const [index, card] of cards.entries()) {
      expect(card.querySelectorAll("select")).toHaveLength(1);
      expect(card.querySelector("select")?.getAttribute("aria-label")).toBe(`${["Portal", "App"][index]} · Login profile`);
      expect(card.textContent).not.toMatch(/DEV|UAT|Default/);
    }
    const dialog = () => node.querySelector<HTMLDialogElement>("dialog")!;
    const button = (scope: ParentNode, label: string) =>
      Array.from(scope.querySelectorAll("button")).find(item => (item.getAttribute("aria-label") ?? item.textContent) === label)!;

    await act(async () => button(node, "Add platform").click());
    expect(dialog().open).toBe(true);
    expect(dialog().querySelectorAll("select")).toHaveLength(2);
    expect(dialog().textContent).not.toMatch(/Environments|DEV|UAT/);
    await act(async () => button(dialog(), "Cancel").click());

    await act(async () => button(cards[0], "Edit platform · Portal").click());
    expect(Array.from(dialog().querySelectorAll("summary strong"), heading => heading.textContent)).toEqual(["DEV", "UAT"]);
    expect(dialog().querySelector('button[aria-pressed]')).toBeNull();
    await act(async () => button(dialog(), "Cancel").click());

    await act(async () => button(cards[1], "Manage profiles · App").click());
    expect(dialog().textContent).toContain("No login profiles");
    await act(async () => button(dialog(), "Add profile").click());
    expect(dialog().querySelectorAll("select")).toHaveLength(1);
    expect(dialog().querySelector<HTMLInputElement>('input[type="password"]')?.required).toBe(true);
    const newProfileName = dialog().querySelector<HTMLInputElement>("input[maxlength='80']");
    expect(newProfileName).toBe(document.activeElement);
    await act(async () => button(dialog(), "Cancel").click());
    expect(onSave).not.toHaveBeenCalled();

    await act(async () => button(cards[0], "Manage profiles · Portal").click());
    expect(dialog().querySelector("h2")?.textContent).toBe("Login profiles");
    expect(dialog().querySelector("h2")).toBe(document.activeElement);
    expect(dialog().textContent).not.toMatch(/Application name|Environments|UAT/);
    await act(async () => {
      const account = dialog().querySelector<HTMLSelectElement>('select[aria-label="Default login"]')!;
      account.value = "QA";
      account.dispatchEvent(new Event("change", { bubbles: true }));
    });
    await act(async () => dialog().querySelector("form")!.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })));
    expect(onSave).toHaveBeenCalledWith([
      { name: "Portal", platform: "web", repository: "admin", environments: [{ ...dev, selected_account: "QA" }, environments[1]] },
      { name: "App", platform: "ios", repository: "mobile", environments: mobileEnvironments },
    ], undefined);

    await act(async () => button(cards[0], "Manage profiles · Portal").click());
    const edit = (input: HTMLInputElement, value: string) => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, value);
      input.dispatchEvent(new Event("input", { bubbles: true }));
    };
    expect(dialog().querySelectorAll("select")).toHaveLength(1);
    const username = dialog().querySelector<HTMLInputElement>('input[autocomplete="off"]')!;
    await act(async () => edit(username, "qa.tester"));
    expect(username.checkValidity()).toBe(true);
    expect(dialog().querySelector("form")?.checkValidity()).toBe(false);
    await act(async () => edit(dialog().querySelector<HTMLInputElement>('input[type="password"]')!, "example-password"));
    expect(dialog().querySelector("form")?.checkValidity()).toBe(true);
    await act(async () => dialog().querySelector("form")!.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })));
    expect(onSave).toHaveBeenLastCalledWith([
      { name: "Portal", platform: "web", repository: "admin", environments: [
        { ...dev, accounts: [{ name: "QA", username: "qa.tester", password: "example-password",
          username_variable: "LUMON_QA_DEV_USER", password_variable: "LUMON_QA_DEV_PASSWORD" }] },
        environments[1],
      ] },
      { name: "App", platform: "ios", repository: "mobile", environments: mobileEnvironments },
    ], undefined);
  } finally {
    await act(async () => root.unmount());
    node.remove();
    for (const key of ["showModal", "close"] as const) {
      if (original[key]) Object.defineProperty(proto, key, original[key]);
      else Reflect.deleteProperty(proto, key);
    }
  }
});
