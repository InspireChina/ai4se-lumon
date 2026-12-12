import type { TestPlatform } from "../../shared/types";
import type { Locale } from "../../shared/i18n";

const en = {
  title: "Test platforms", add: "Add platform", edit: "Edit platform", app: "Application name",
  platform: "Platform", repo: "Workspace repository", selectRepo: "Select a repository",
  launch: "Startup command", loginAccounts: "Login accounts", noAccounts: "No accounts",
  addAccount: "Add account", note: "Note", legacyAccount: "Existing account", manage: "Manage accounts", remove: "Remove", cancel: "Cancel",
  username: "Username", loginPassword: "Password (optional)", savedPassword: "Saved password",
  save: "Save", saveTriggers: "Save trigger settings", savePlatforms: "Save platform settings", saving: "Saving…", revert: "Discard changes", duplicate: "Use a distinct name for each item.",
  required: "Complete the required fields",
  appUrl: "App URL", startupUrlRequired: "Set an App URL for the startup command.",
  environment: "Environment", buildCommand: "Build command", testAccounts: "Test accounts",
  localBuild: "Build from source", xcodeBuild: "Xcode build",
  setup: "Setup before recording",
  addStep: "Add step", selector: "Selector", variable: "QA variable",
  click: "Click", fill: "Fill", wait: "Wait for", capability: "Capability",
};
export type PlatformLabels = typeof en;

const zhTW: PlatformLabels = {
  title: "測試平台", add: "新增平台", edit: "編輯平台", app: "應用名稱", platform: "平台", repo: "工作區儲存庫",
  selectRepo: "選擇儲存庫", launch: "啟動命令", loginAccounts: "登入帳號", noAccounts: "沒有帳號",
  addAccount: "新增帳號", note: "備註", legacyAccount: "既有帳號", manage: "管理帳號", remove: "移除",
  username: "帳號", loginPassword: "密碼（選填）", savedPassword: "已儲存密碼",
  cancel: "取消", save: "儲存", saveTriggers: "儲存觸發設定", savePlatforms: "儲存平台設定", saving: "儲存中…", revert: "還原變更", duplicate: "請使用不同的名稱",
  required: "請完成必填欄位",
  appUrl: "應用網址", startupUrlRequired: "請為啟動命令設定應用網址。",
  environment: "環境", buildCommand: "建置命令", testAccounts: "測試帳號",
  localBuild: "從原始碼構建", xcodeBuild: "Xcode 建置",
  setup: "錄影前準備",
  addStep: "新增步驟", selector: "定位器", variable: "QA 變數",
  click: "點擊", fill: "填入", wait: "等待顯示", capability: "能力對照",
};
const zhCN: PlatformLabels = {
  title: "测试平台", add: "添加平台", edit: "编辑平台", app: "应用名称", platform: "平台", repo: "工作区仓库",
  selectRepo: "选择仓库", launch: "启动命令", loginAccounts: "登录账号", noAccounts: "没有账号",
  addAccount: "添加账号", note: "备注", legacyAccount: "已有账号", manage: "管理账号", remove: "移除",
  username: "账号", loginPassword: "密码（选填）", savedPassword: "已保存密码",
  cancel: "取消", save: "保存", saveTriggers: "保存触发配置", savePlatforms: "保存平台配置", saving: "保存中…", revert: "还原更改", duplicate: "请使用不同的名称",
  required: "请完成必填字段",
  appUrl: "应用网址", startupUrlRequired: "请为启动命令设置应用网址。",
  environment: "环境", buildCommand: "构建命令", testAccounts: "测试账号",
  localBuild: "从源代码构建", xcodeBuild: "Xcode 构建",
  setup: "录屏前准备",
  addStep: "添加步骤", selector: "定位器", variable: "QA 变量",
  click: "点击", fill: "填入", wait: "等待显示", capability: "能力对照",
};
export const platformLabels: Record<Locale, PlatformLabels> = { en, "zh-TW": zhTW, "zh-CN": zhCN };

export const platformNames: Record<TestPlatform, string> = { web: "Web", ios: "iOS", android: "Android" };

export function testTargetLabel(
  platform: TestPlatform | "capability" | null,
  target: string | null | undefined,
  locale: Locale,
): string {
  if (platform === "capability") {
    return [platformLabels[locale].capability, target].filter(Boolean).join(" · ");
  }
  return target || (platform ? platformNames[platform] : "");
}
