import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { ApiError } from "../../app/api";
import { I18nProvider } from "../../shared/i18n";
import { AutoTestPlatforms } from "./AutoTestPlatforms";
import { newEnvironment } from "./PlatformEditor";

afterEach(() => vi.unstubAllGlobals());

beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  // jsdom implements the element but not its native modal methods.
  const proto = HTMLDialogElement.prototype;
  const original = Object.getOwnPropertyDescriptors(proto);
  Object.defineProperties(proto, {
    showModal: { configurable: true, value(this: HTMLDialogElement) { this.open = true; } },
    close: { configurable: true, value(this: HTMLDialogElement) { this.open = false; } },
  });
  return () => {
    for (const key of ["showModal", "close"] as const) {
      if (original[key]) Object.defineProperty(proto, key, original[key]);
      else Reflect.deleteProperty(proto, key);
    }
  };
});

const button = (scope: ParentNode, label: string) =>
  Array.from(scope.querySelectorAll("button")).find(item => (item.getAttribute("aria-label") ?? item.textContent) === label)!;

function edit(input: HTMLInputElement | HTMLTextAreaElement, value: string): void {
  const proto = input instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
  Object.getOwnPropertyDescriptor(proto, "value")!.set!.call(input, value);
  input.dispatchEvent(new Event("input", { bubbles: true }));
}

function select(field: HTMLSelectElement, value: string): void {
  field.value = value;
  field.dispatchEvent(new Event("change", { bubbles: true }));
}

it("lists usernames and saves several accounts with notes while preserving other environments", async () => {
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
  try {
    await act(async () => root.render(<I18nProvider><AutoTestPlatforms profiles={[
      { name: "Portal", platform: "web", repository: "admin", environments },
      { name: "App", platform: "ios", repository: "mobile", environments: mobileEnvironments },
    ]} repositories={["admin","mobile"]} onSave={onSave} onDirtyChange={vi.fn()}/></I18nProvider>));
    const cards = node.querySelectorAll("article");
    expect(cards).toHaveLength(2);
    expect(cards[0].querySelector(".at-card-identity .lucide-monitor")).not.toBeNull();
    expect(cards[1].querySelector(".at-card-identity .lucide-ios")).not.toBeNull();
    expect(button(cards[0], "Open URL · Portal").getAttribute("aria-expanded")).toBe("false");
    expect(button(cards[0], "Open URL · Portal").textContent).toContain("qa.example.test:3333");
    expect(button(cards[0], "Open URL · Portal").textContent).not.toContain("/login");
    expect(button(cards[1], "Local build · App").textContent).toContain("Custom command");
    expect(button(cards[1], "Local build · App").textContent).not.toContain("xcodebuild");
    await act(async () => button(cards[0], "Open URL · Portal").click());
    expect(cards[0].querySelector<HTMLInputElement>('input[type="url"]')?.value).toBe(dev.app_url);
    await act(async () => button(cards[1], "Local build · App").click());
    expect(cards[0].querySelector(".at-source-fields")?.hasAttribute("hidden")).toBe(true);
    expect(cards[1].querySelector("textarea")?.value).toBe("xcodebuild");
    expect(cards[1].textContent).not.toContain("build/App.app");
    for (const card of cards) {
      expect(card.querySelectorAll("select")).toHaveLength(0);
      expect(card.textContent).not.toMatch(/DEV|UAT|Default/);
    }
    expect(cards[0].textContent).not.toContain("qa.viewer");
    expect(button(cards[0], "Manage accounts · Portal").textContent).toContain("2");
    const dialog = () => node.querySelector<HTMLDialogElement>("dialog")!;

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
    expect(dialog().querySelector(".at-dialog-heading .lucide-key-round")).not.toBeNull();
    expect(dialog().querySelector("h2")).toBe(document.activeElement);
    expect(dialog().textContent).not.toMatch(/Application name|Startup command/);
    expect(dialog().querySelectorAll("select")).toHaveLength(1);
    const username = dialog().querySelector<HTMLInputElement>('input[autocomplete="off"]')!;
    await act(async () => edit(username, "qa.tester"));
    await act(async () => button(dialog(), "Add account").click());
    expect(document.activeElement).toBe(Array.from(dialog().querySelectorAll("input[maxlength='512']")).at(-1));
    const environment = dialog().querySelector("select")!;
    await act(async () => select(environment, "1"));
    await act(async () => button(dialog(), "Save").click());
    expect(environment.value).toBe("0");
    expect(dialog().querySelector('[role="alert"]')?.textContent).toBe("Complete the required fields");
    expect(onSave).not.toHaveBeenCalled();
    const addedUsername = Array.from(dialog().querySelectorAll<HTMLInputElement>("input[maxlength='512']")).at(-1)!;
    const addedNote = Array.from(dialog().querySelectorAll<HTMLInputElement>("input[maxlength='240']")).at(-1)!;
    await act(async () => {
      edit(addedUsername, "qa.editor");
      edit(addedNote, "Can edit drafts");
    });
    expect(dialog().querySelector("form")?.checkValidity()).toBe(true);
    onSave.mockRejectedValueOnce(new ApiError(409, "Platform settings changed."));
    await act(async () => button(dialog(), "Save").click());
    expect(dialog().querySelector('[role="alert"]')?.textContent).toBe("Platform settings changed.");
    expect(addedUsername.value).toBe("qa.editor");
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
  }
});

const buildCommand = "node scripts/ios-dev.cjs --build-only";

it.each([
  ["ios", "iOS", false], ["ios", "iOS", true], ["android", "Android", false], ["android", "Android", true],
] as const)("creates a %s DEV platform with a repository and command (%s, name taken: %s)", async (platform, label, taken) => {
  const command = taken ? `node scripts/${platform}-dev.cjs --build-only` : "";
  const node = document.createElement("div");
  document.body.append(node);
  const root = createRoot(node);
  const onSave = vi.fn(async () => true);
  const web = { name: "MBPASS-APP", platform: "web" as const, repository: "admin", environments: [newEnvironment("DEV", "development")] };
  const existing = taken ? [web] : [];
  try {
    await act(async () => root.render(<I18nProvider><AutoTestPlatforms profiles={existing} version="v1"
      repositories={["admin", "mbpass-app"]} onSave={onSave} onDirtyChange={vi.fn()} /></I18nProvider>));
    await act(async () => button(node, "Add platform").click());
    const dialog = node.querySelector("dialog")!;
    await act(async () => edit(dialog.querySelector('input[type="url"]')!, "http://localhost:3000"));
    await act(async () => select(dialog.querySelector("select")!, platform));
    expect(dialog.querySelector(`.at-dialog-heading .lucide-${platform}`)).not.toBeNull();
    expect(Array.from(dialog.querySelectorAll("label > span"), span => span.textContent))
      .toEqual(["Platform", "Workspace repository", "Fetch URL", "Build command"]);
    expect(dialog.querySelector("input:not([type=url]), .at-setup")).toBeNull();
    expect(dialog.querySelector("form")?.checkValidity()).toBe(false);
    await act(async () => select(dialog.querySelectorAll("select")[1], "mbpass-app"));
    expect(dialog.querySelector("textarea")!.required).toBe(false);
    expect(dialog.querySelector("textarea")!.placeholder).toContain("Agent");
    await act(async () => edit(dialog.querySelector("textarea")!, command));
    await act(async () => button(dialog, "Save").click());
    expect(onSave).toHaveBeenCalledWith([...existing, {
      name: taken ? `mbpass-app (${label})` : "mbpass-app", platform, repository: "mbpass-app",
      environments: [{ ...newEnvironment("DEV", "development"), build_command: command }],
    }], "v1");
  } finally {
    await act(async () => root.unmount());
    node.remove();
  }
});

it("edits only the selected iOS build command and keeps existing accounts, overrides and environments", async () => {
  const node = document.createElement("div");
  document.body.append(node);
  const root = createRoot(node);
  const onSave = vi.fn(async () => true);
  const dev = {
    ...newEnvironment("DEV", "development"), startup_command: "yarn ios",
    accounts: [{ username: "qa.viewer", note: "Viewer", credential_id: "00000000-0000-4000-8000-000000000001" }],
  };
  const uat = {
    ...newEnvironment("UAT", "uat"), build_command: "yarn build:uat", app_path: "build/App.app",
    bundle_id: "com.example.app", setup: [{ action: "wait" as const, selector: "ready", environment_variable: "" }],
  };
  const ios = { name: "MBPass App", platform: "ios" as const, repository: "mbpass-app", environments: [dev, uat] };
  try {
    await act(async () => root.render(<I18nProvider><AutoTestPlatforms profiles={[ios]} version="v2"
      repositories={["mbpass-app"]} onSave={onSave} onDirtyChange={vi.fn()} /></I18nProvider>));
    const card = node.querySelector("article")!;
    expect(card.textContent).not.toMatch(/qa.viewer|yarn ios|Bundle ID|\.app/);
    expect(button(card, "Manage accounts · MBPass App").textContent).toContain("Manage accounts");
    await act(async () => button(card, "Local build · MBPass App").click());
    expect(card.querySelector(".at-card-account .at-count")?.textContent).toBe("1");
    const command = card.querySelector("textarea")!;
    expect(command.value).toBe("");
    expect(command.placeholder).toContain("Agent");
    expect(button(card, "Local build · MBPass App").textContent).toContain("Agent decides");
    await act(async () => edit(command, "wrong"));
    expect(button(card, "Local build · MBPass App").textContent).toContain("Custom command");
    await act(async () => button(node, "Discard changes").click());
    expect(command.value).toBe("");
    await act(async () => edit(command, buildCommand));
    onSave.mockResolvedValueOnce(false);
    await act(async () => button(node, "Save platform settings").click());
    expect(command.value).toBe(buildCommand);
    expect(button(node, "Save platform settings").disabled).toBe(false);
    await act(async () => button(node, "Save platform settings").click());
    expect(onSave).toHaveBeenLastCalledWith([{ ...ios, environments: [{ ...dev, build_command: buildCommand }, uat] }], "v2");

    expect(node.querySelector(".at-platform-actions")).toBeNull();
    await act(async () => button(card, "Edit platform · MBPass App").click());
    const dialog = node.querySelector("dialog")!;
    expect(Array.from(dialog.querySelectorAll("label > span"), span => span.textContent))
      .toEqual(["Environment", "Workspace repository", "Fetch URL", "Build command"]);
    await act(async () => select(dialog.querySelector("select")!, "1"));
    expect(dialog.querySelector("textarea")?.value).toBe("yarn build:uat");
    expect(dialog.querySelector("input:not([type=url]), .at-setup")).toBeNull();
    await act(async () => edit(dialog.querySelector("textarea")!, "yarn prepare\nyarn build:uat"));
    await act(async () => button(dialog, "Save").click());
    expect(onSave).toHaveBeenLastCalledWith([{ ...ios, environments: [
      dev, { ...uat, build_command: "yarn prepare\nyarn build:uat" },
    ] }], "v2");
  } finally {
    await act(async () => root.unmount());
    node.remove();
  }
});

it("saves an Android Fetch URL without a build command", async () => {
  const node = document.createElement("div");
  document.body.append(node);
  const root = createRoot(node);
  const onSave = vi.fn(async () => true);
  try {
    await act(async () => root.render(<I18nProvider><AutoTestPlatforms profiles={[]} version="v1"
      repositories={["mobile"]} onSave={onSave} onDirtyChange={vi.fn()} /></I18nProvider>));
    await act(async () => button(node, "Add platform").click());
    const dialog = node.querySelector("dialog")!;
    await act(async () => select(dialog.querySelector("select")!, "android"));
    await act(async () => select(dialog.querySelectorAll("select")[1], "mobile"));
    const url = "https://files.example.test/mobile.apk";
    await act(async () => edit(dialog.querySelector('input[type="url"]')!, url));
    expect(dialog.querySelector("textarea")).toBeNull();
    await act(async () => button(dialog, "Save").click());
    expect(onSave).toHaveBeenCalledWith([expect.objectContaining({
      environments: [expect.objectContaining({ fetch_url: url })],
    })], "v1");
  } finally {
    await act(async () => root.unmount());
    node.remove();
  }
});

it("switches a saved APK download to its existing local command without changing other environments", async () => {
  const node = document.createElement("div");
  const root = createRoot(node);
  const onSave = vi.fn(async () => true);
  const dev = { ...newEnvironment("DEV", "development"), fetch_url: "**********", build_command: "yarn build:dev" };
  const uat = { ...newEnvironment("UAT", "uat"), fetch_url: "**********" };
  const android = { name: "App", platform: "android" as const, repository: "mobile", environments: [dev, uat] };
  try {
    await act(async () => root.render(<I18nProvider><AutoTestPlatforms profiles={[android]} version="v1"
      repositories={["mobile"]} onSave={onSave} onDirtyChange={vi.fn()} /></I18nProvider>));
    await act(async () => button(node, "Download · App").click());
    expect(node.querySelector("textarea")).toBeNull();
    await act(async () => button(node, "Switch to local build").click());
    expect(button(node, "Local build · App").getAttribute("aria-expanded")).toBe("true");
    expect(node.querySelector("textarea")?.value).toBe("yarn build:dev");
    expect(onSave).not.toHaveBeenCalled();
    await act(async () => button(node, "Save platform settings").click());
    expect(onSave).toHaveBeenCalledWith([{ ...android, environments: [{ ...dev, fetch_url: null }, uat] }], "v1");
  } finally {
    await act(async () => root.unmount());
  }
});

it("summarizes only saved download hosts and restores them when edits are discarded", async () => {
  const node = document.createElement("div");
  const root = createRoot(node);
  const dev = newEnvironment("DEV", "development");
  try {
    await act(async () => root.render(<I18nProvider><AutoTestPlatforms profiles={[
      { name: "Portal", platform: "web", repository: "admin", environments: [dev] },
      { name: "App", platform: "android", repository: "mobile", environments: [{ ...dev, fetch_url: "**********" }] },
    ]} previews={{ App: { DEV: "https://files.example.test/app.apk" } }}
      repositories={["admin", "mobile"]} onSave={vi.fn()} onDirtyChange={vi.fn()} /></I18nProvider>));
    expect(button(node, "App URL · Portal").textContent).toContain("Not configured");
    const source = button(node, "Download · App");
    expect(source.textContent).toContain("files.example.test");
    expect(source.textContent).not.toContain("app.apk");
    await act(async () => source.click());
    await act(async () => button(node, "Replace URL").click());
    const input = node.querySelector<HTMLInputElement>("article:last-of-type input")!;
    await act(async () => edit(input, "https://private.example.test/new.apk?signature=fixture"));
    expect(source.textContent).toBe("Download");
    expect(source.getAttribute("aria-describedby")).toBeNull();
    await act(async () => button(node, "Discard changes").click());
    expect(source.textContent).toContain("files.example.test");
  } finally {
    await act(async () => root.unmount());
  }
});

it("shows saved links by environment and never substitutes the preview for the secret", async () => {
  const node = document.createElement("div");
  document.body.append(node);
  const root = createRoot(node);
  const onSave = vi.fn(async () => true);
  const dev = { ...newEnvironment("DEV", "development"), fetch_url: "**********" };
  const uat = { ...newEnvironment("UAT", "uat"), fetch_url: "**********" };
  const mobile = { name: "App", platform: "android" as const, repository: "mobile", environments: [dev, uat] };
  const previews = { App: { DEV: "https://api.example.test/repos/team/mobile/actions/workflows/android-dev.yml",
    UAT: "https://files.example.test/app.apk" } };
  try {
    await act(async () => root.render(<I18nProvider><AutoTestPlatforms profiles={[mobile]} version="v1"
      previews={previews} repositories={["mobile"]} onSave={onSave} onDirtyChange={vi.fn()} /></I18nProvider>));
    await act(async () => button(node, "Download · App").click());
    expect(node.querySelector("article code")?.textContent).toBe(previews.App.DEV);
    await act(async () => button(node, "Edit platform · App").click());
    const dialog = node.querySelector("dialog")!;
    expect(dialog.querySelector("code")?.textContent).toBe(previews.App.DEV);
    await act(async () => select(dialog.querySelector("select")!, "1"));
    expect(dialog.querySelector("code")?.textContent).toBe(previews.App.UAT);
    await act(async () => button(dialog, "Replace URL").click());
    const input = dialog.querySelector("input")!;
    expect(input.value).toBe("");
    await act(async () => input.blur());
    expect(dialog.querySelector("code")?.textContent).toBe(previews.App.UAT);
    await act(async () => button(dialog, "Replace URL").click());
    const url = "https://files.example.test/new.apk?signature=fixture";
    await act(async () => edit(dialog.querySelector("input")!, url));
    expect(dialog.querySelector("input")?.type).toBe("password");
    await act(async () => button(dialog, "Save").click());
    expect(onSave).toHaveBeenCalledWith([{ ...mobile, environments: [dev, { ...uat, fetch_url: url }] }], "v1");
  } finally {
    await act(async () => root.unmount());
    node.remove();
  }
});
