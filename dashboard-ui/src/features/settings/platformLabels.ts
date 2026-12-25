import type { CasePlatform } from "../../shared/types";
import type { Locale } from "../../shared/i18n";

const en = {
  loadingColumns: "Loading Jira columns…", connectJira: "Configure Jira first", chooseColumn: "Select a column",
  columnsFailed: "Couldn’t load Jira columns. Check the Jira connection.", noColumns: "No board columns match this Jira project.",
  distinctColumns: "Select three different Jira statuses.",
  missingColumn: "A saved status is no longer on the board. Select a new column.", retryColumns: "Retry",
  title: "Shared test platforms", add: "Add platform", edit: "Edit platform", app: "Application name",
  platform: "Platform", repo: "Workspace repository", selectRepo: "Select a repository",
  launch: "Startup command", loginAccounts: "Login accounts", noAccounts: "No accounts",
  addAccount: "Add account", note: "Note", legacyAccount: "Existing account", manage: "Manage accounts", remove: "Remove", cancel: "Cancel",
  username: "Username", loginPassword: "Password (optional)", savedPassword: "Saved password",
  save: "Save", saveTriggers: "Save trigger settings", savePlatforms: "Save platform settings", saving: "Saving…", revert: "Discard changes", duplicate: "Use a distinct name for each item.",
  required: "Complete the required fields",
  appUrl: "App URL", startupUrlRequired: "Set an App URL for the startup command.",
  environment: "Environment", fetchUrl: "Fetch URL", buildCommand: "Build command", testAccounts: "Test accounts",
  direct: "Open URL", start: "Start locally", download: "Download", build: "Local build", optionalUrl: "Optional. Leave blank to build locally.",
  replaceUrl: "Replace URL", localBuild: "Switch to local build", autoBuild: "Let the Agent choose the build command",
  customCommand: "Custom command", agentCommand: "Agent decides",
  setup: "Agent setup steps",
  addStep: "Add step", selector: "Selector", variable: "QA variable",
  click: "Click", fill: "Fill", wait: "Wait for", capability: "Capability",
};
export type PlatformLabels = typeof en;

const zhTW: PlatformLabels = {
  loadingColumns: "正在載入 Jira 欄位…", connectJira: "請先設定 Jira", chooseColumn: "選擇看板欄位",
  columnsFailed: "無法載入看板欄位，請檢查 Jira 連線。", noColumns: "此 Jira 專案沒有可用的看板欄位。",
  distinctColumns: "請選擇三個不同的 Jira 狀態。",
  missingColumn: "已儲存的狀態已不在看板上，請重新選擇欄位。", retryColumns: "重試",
  title: "共用測試平台", add: "新增平台", edit: "編輯平台", app: "應用名稱", platform: "平台", repo: "工作區儲存庫",
  selectRepo: "選擇儲存庫", launch: "啟動命令", loginAccounts: "登入帳號", noAccounts: "沒有帳號",
  addAccount: "新增帳號", note: "備註", legacyAccount: "既有帳號", manage: "管理帳號", remove: "移除",
  username: "帳號", loginPassword: "密碼（選填）", savedPassword: "已儲存密碼",
  cancel: "取消", save: "儲存", saveTriggers: "儲存觸發設定", savePlatforms: "儲存平台設定", saving: "儲存中…", revert: "還原變更", duplicate: "請使用不同的名稱",
  required: "請完成必填欄位",
  appUrl: "應用網址", startupUrlRequired: "請為啟動命令設定應用網址。",
  environment: "環境", fetchUrl: "下載網址", buildCommand: "建置命令", testAccounts: "測試帳號",
  direct: "直接開啟網址", start: "本機啟動", download: "下載成品", build: "本機建置", optionalUrl: "選填，留空時使用本機建置",
  replaceUrl: "更換網址", localBuild: "改用本機建置", autoBuild: "由 Agent 選擇建置命令",
  customCommand: "自訂命令", agentCommand: "由 Agent 選擇命令",
  setup: "Agent 準備步驟",
  addStep: "新增步驟", selector: "定位器", variable: "QA 變數",
  click: "點擊", fill: "填入", wait: "等待顯示", capability: "能力對照",
};
const zhCN: PlatformLabels = {
  loadingColumns: "正在加载 Jira 看板列…", connectJira: "请先配置 Jira", chooseColumn: "选择看板列",
  columnsFailed: "无法加载看板列，请检查 Jira 连接。", noColumns: "此 Jira 项目没有可用的看板列。",
  distinctColumns: "请选择三个不同的 Jira 状态。",
  missingColumn: "已保存的状态已不在看板上，请重新选择看板列。", retryColumns: "重试",
  title: "共享测试平台", add: "添加平台", edit: "编辑平台", app: "应用名称", platform: "平台", repo: "工作区仓库",
  selectRepo: "选择仓库", launch: "启动命令", loginAccounts: "登录账号", noAccounts: "没有账号",
  addAccount: "添加账号", note: "备注", legacyAccount: "已有账号", manage: "管理账号", remove: "移除",
  username: "账号", loginPassword: "密码（选填）", savedPassword: "已保存密码",
  cancel: "取消", save: "保存", saveTriggers: "保存触发配置", savePlatforms: "保存平台配置", saving: "保存中…", revert: "还原更改", duplicate: "请使用不同的名称",
  required: "请完成必填字段",
  appUrl: "应用网址", startupUrlRequired: "请为启动命令设置应用网址。",
  environment: "环境", fetchUrl: "下载地址", buildCommand: "构建命令", testAccounts: "测试账号",
  direct: "直接打开网址", start: "本地启动", download: "下载成品", build: "本地构建", optionalUrl: "选填，留空时使用本地构建",
  replaceUrl: "更换地址", localBuild: "改用本地构建", autoBuild: "由 Agent 选择构建命令",
  customCommand: "自定义命令", agentCommand: "由 Agent 选择命令",
  setup: "Agent 准备步骤",
  addStep: "添加步骤", selector: "定位器", variable: "QA 变量",
  click: "点击", fill: "填入", wait: "等待显示", capability: "能力对照",
};
export const platformLabels: Record<Locale, PlatformLabels> = { en, "zh-TW": zhTW, "zh-CN": zhCN };

export const platformNames: Record<CasePlatform, string> = {
  web: "Web", ios: "iOS", android: "Android", backend: "Backend",
};

export function testTargetLabel(
  platform: CasePlatform | "capability" | null,
  target: string | null | undefined,
  locale: Locale,
): string {
  if (platform === "capability") {
    return [platformLabels[locale].capability, target].filter(Boolean).join(" · ");
  }
  return target || (platform ? platformNames[platform] : "");
}
