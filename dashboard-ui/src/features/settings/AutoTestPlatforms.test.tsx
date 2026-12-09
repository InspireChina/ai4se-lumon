import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, expect, it, vi } from "vitest";
import { I18nProvider } from "../../shared/i18n";
import { AutoTestPlatforms } from "./AutoTestPlatforms";
import { newEnvironment } from "./PlatformEditor";

afterEach(() => vi.unstubAllGlobals());

it("lists usernames and saves several accounts with notes while preserving other environments", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  const node = document.createElement("div");
  document.body.append(node);
  const root = createRoot(node);
  const legacy = { note: "Test manager", username_variable: "LUMON_QA_DEV_USER", password_variable: "LUMON_QA_DEV_PASSWORD" };
  const viewer = { ...legacy, note: "Read-only access", username: "qa.viewer" };
  const dev = {
    ...newEnvironment("DEV", "development"), accounts: [legacy, viewer],
    app_url: "https://qa.example.test:3333/login?mode=fixture",
  };
  const uat = {
    ...newEnvironment("UAT", "uat"),
    description: "Acceptance",
    startup_command: "yarn start:uat",
    app_url: "https://uat.example.test",
    accounts: [{ ...viewer, credential_id: "00000000-0000-4000-8000-000000000001" }],
  };
  const environments = [dev, uat];
  const mobileEnvironments = [{
    ...newEnvironment("DEV", "development"), build_command: "xcodebuild", app_path: "build/App.app",
  }];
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
    expect(cards[0].querySelector(".at-card-target")?.textContent).toBe("https://qa.example.test:3333");
    expect(cards[1].querySelector(".at-card-target")?.textContent).toBe("build/App.app");
    for (const card of cards) {
      expect(card.querySelectorAll("select")).toHaveLength(0);
      expect(card.textContent).not.toMatch(/DEV|UAT|Default/);
    }
    expect(Array.from(cards[0].querySelectorAll("li"), item => item.textContent)).toEqual(["Test manager", "qa.viewer"]);
    const dialog = () => node.querySelector<HTMLDialogElement>("dialog")!;
    const button = (scope: ParentNode, label: string) =>
      Array.from(scope.querySelectorAll("button")).find(item => (item.getAttribute("aria-label") ?? item.textContent) === label)!;
    const edit = (input: HTMLInputElement, value: string) => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, value);
      input.dispatchEvent(new Event("input", { bubbles: true }));
    };

    await act(async () => button(node, "Add platform").click());
    expect(dialog().open).toBe(true);
    expect(dialog().querySelectorAll("select")).toHaveLength(2);
    expect(dialog().textContent).not.toMatch(/Environments|DEV|UAT/);
    await act(async () => button(dialog(), "Cancel").click());

    await act(async () => button(cards[0], "Edit platform · Portal").click());
    expect(dialog().querySelectorAll("select")).toHaveLength(3);
    const appName = dialog().querySelector<HTMLInputElement>("input[maxlength='80']")!;
    await act(async () => edit(appName, "Renamed Portal"));
    const startup = dialog().querySelector<HTMLInputElement>('input[maxlength="1024"]')!;
    const url = dialog().querySelector<HTMLInputElement>('input[type="url"]')!;
    await act(async () => {
      edit(startup, "yarn start:dev");
      edit(url, "");
    });
    await act(async () => button(dialog(), "Save").click());
    expect(dialog().querySelector('[role="alert"]')?.textContent).toBe("Set an App URL for the startup command.");
    expect(onSave).not.toHaveBeenCalled();
    await act(async () => edit(url, "http://127.0.0.1:4173"));
    await act(async () => button(dialog(), "Save").click());
    expect(onSave).toHaveBeenLastCalledWith([
      { name: "Renamed Portal", platform: "web", repository: "admin", environments: [
        { ...dev, startup_command: "yarn start:dev", app_url: "http://127.0.0.1:4173" }, uat,
      ] },
      { name: "App", platform: "ios", repository: "mobile", environments: mobileEnvironments },
    ], undefined);
    onSave.mockClear();

    await act(async () => button(cards[1], "Manage accounts · App").click());
    expect(dialog().textContent).toContain("No accounts");
    await act(async () => button(dialog(), "Add account").click());
    expect(dialog().querySelectorAll("select")).toHaveLength(0);
    const password = dialog().querySelector<HTMLInputElement>('input[type="password"]')!;
    expect(password.required).toBe(false);
    expect(password.labels?.[0]?.textContent).toBe("Password (optional)");
    const newUsername = dialog().querySelector<HTMLInputElement>("input[maxlength='512']");
    expect(newUsername).toBe(document.activeElement);
    expect(dialog().querySelector("form")?.checkValidity()).toBe(false);
    await act(async () => button(dialog(), "Cancel").click());
    expect(onSave).not.toHaveBeenCalled();

    await act(async () => button(cards[0], "Manage accounts · Portal").click());
    expect(dialog().querySelector("h2")?.textContent).toBe("Login accounts");
    expect(dialog().querySelector("h2")).toBe(document.activeElement);
    expect(dialog().textContent).not.toMatch(/Application name|Startup command/);
    expect(dialog().querySelectorAll("select")).toHaveLength(1);
    const username = dialog().querySelector<HTMLInputElement>('input[autocomplete="off"]')!;
    await act(async () => edit(username, "qa.tester"));
    await act(async () => button(dialog(), "Add account").click());
    const addedUsername = Array.from(dialog().querySelectorAll<HTMLInputElement>("input[maxlength='512']")).at(-1)!;
    const addedNote = Array.from(dialog().querySelectorAll<HTMLInputElement>("input[maxlength='240']")).at(-1)!;
    expect(addedUsername).toBe(document.activeElement);
    await act(async () => {
      edit(addedUsername, "qa.editor");
      edit(addedNote, "Can edit drafts");
    });
    expect(dialog().querySelector("form")?.checkValidity()).toBe(true);
    await act(async () => button(dialog(), "Save").click());
    expect(onSave).toHaveBeenLastCalledWith([
      { name: "Portal", platform: "web", repository: "admin", environments: [
        { ...dev, accounts: [{ ...legacy, username: "qa.tester" }, viewer, {
          note: "Can edit drafts", username: "qa.editor",
        }] },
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
