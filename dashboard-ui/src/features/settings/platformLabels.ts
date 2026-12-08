import type { Locale } from "../../shared/i18n";

const en = {
  title: "Test platforms", add: "Add platform", edit: "Edit platform", app: "Application name",
  platform: "Platform", repo: "Workspace repository", selectRepo: "Select a repository",
  launch: "Startup command", loginAccounts: "Login accounts", noAccounts: "No accounts",
  addAccount: "Add account", note: "Note", legacyAccount: "Existing account", manage: "Manage accounts", remove: "Remove", cancel: "Cancel",
  username: "Username", loginPassword: "Password (optional)", savedPassword: "Saved password",
  save: "Save", savePlatforms: "Save platform settings", saving: "Saving…", revert: "Discard changes", duplicate: "Use a distinct name for each item.",
  required: "Complete the required fields",
  appUrl: "App URL", urlHint: "Enter an HTTP or HTTPS URL. Leave this field empty to build from source.", buildCommand: "Build command",
  customBuild: "Custom build", detectApp: "Find simulator app automatically",
  appPath: "Simulator .app path (optional)", bundleId: "Bundle ID (optional)", setup: "Setup before recording",
  addStep: "Add step", selector: "Selector", variable: "QA variable",
  iosUseHint: "Codex Computer Use explores the app in Simulator. You can leave Appium login selectors unset.", click: "Click", fill: "Fill",
  wait: "Wait for", capabilitySettings: "Workspace Capabilities & approved MCP", useCapabilities: "Use Workspace Capabilities",
  mcpHint: "Approve only trusted MCP servers with read-only access limited to non-production data.", noMcp: "No eligible MCP servers configured.", mcpUnavailable: "Could not load the MCP list.",
  mcpLoading: "Loading MCP servers…", capability: "Capability",
};
export type PlatformLabels = typeof en;

const zhTW: PlatformLabels = {
  title: "測試平台", add: "新增平台", edit: "編輯平台", app: "應用名稱", platform: "平台", repo: "工作區儲存庫",
  selectRepo: "選擇儲存庫", launch: "啟動命令", loginAccounts: "登入帳號", noAccounts: "沒有帳號",
  addAccount: "新增帳號", note: "備註", legacyAccount: "既有帳號", manage: "管理帳號", remove: "移除",
  username: "帳號", loginPassword: "密碼（選填）", savedPassword: "已儲存密碼",
  cancel: "取消", save: "儲存", savePlatforms: "儲存平台設定", saving: "儲存中…", revert: "還原變更", duplicate: "請使用不同的名稱",
  required: "請完成必填欄位",
  appUrl: "應用網址", urlHint: "輸入 HTTP 或 HTTPS 網址。留空時從原始碼構建", buildCommand: "構建命令",
  customBuild: "自訂構建", detectApp: "自動尋找模擬器應用程式",
  appPath: "模擬器 .app 相對路徑（可選）", bundleId: "Bundle ID（可選）", setup: "錄影前準備",
  addStep: "新增步驟", selector: "定位器", variable: "QA 變數",
  iosUseHint: "Codex Computer Use 會直接在 Simulator 視窗探索應用程式，無需設定 Appium 登入選擇器", click: "點擊", fill: "填入",
  wait: "等待顯示", capabilitySettings: "Workspace Capabilities 與核准 MCP 對照", useCapabilities: "使用 Workspace Capabilities",
  mcpHint: "只核准可信且僅有非生產資料唯讀權限的 MCP 伺服器", noMcp: "沒有可供核准的 MCP 伺服器", mcpUnavailable: "無法載入 MCP 清單",
  mcpLoading: "正在載入 MCP 伺服器…", capability: "能力對照",
};
const zhCN: PlatformLabels = {
  title: "测试平台", add: "添加平台", edit: "编辑平台", app: "应用名称", platform: "平台", repo: "工作区仓库",
  selectRepo: "选择仓库", launch: "启动命令", loginAccounts: "登录账号", noAccounts: "没有账号",
  addAccount: "添加账号", note: "备注", legacyAccount: "已有账号", manage: "管理账号", remove: "移除",
  username: "账号", loginPassword: "密码（选填）", savedPassword: "已保存密码",
  cancel: "取消", save: "保存", savePlatforms: "保存平台配置", saving: "保存中…", revert: "还原更改", duplicate: "请使用不同的名称",
  required: "请完成必填字段",
  appUrl: "应用网址", urlHint: "输入 HTTP 或 HTTPS 网址。留空时从源代码构建", buildCommand: "构建命令",
  customBuild: "自定义构建", detectApp: "自动查找模拟器应用",
  appPath: "模拟器 .app 相对路径（可选）", bundleId: "Bundle ID（可选）", setup: "录屏前准备",
  addStep: "添加步骤", selector: "定位器", variable: "QA 变量",
  iosUseHint: "Codex Computer Use 会直接在 Simulator 窗口探索应用，无需设置 Appium 登录定位器", click: "点击", fill: "填入",
  wait: "等待显示", capabilitySettings: "Workspace Capabilities 与批准的 MCP 对照", useCapabilities: "使用 Workspace Capabilities",
  mcpHint: "只批准可信且仅有非生产数据只读权限的 MCP 服务器", noMcp: "没有可供批准的 MCP 服务器", mcpUnavailable: "无法加载 MCP 列表",
  mcpLoading: "正在加载 MCP 服务器…", capability: "能力对照",
};
export const platformLabels: Record<Locale, PlatformLabels> = { en, "zh-TW": zhTW, "zh-CN": zhCN };

export function testTargetLabel(
  platform: "web" | "ios" | "capability" | null,
  target: string | null | undefined,
  locale: Locale,
): string {
  if (platform === "capability") {
    return [platformLabels[locale].capability, target].filter(Boolean).join(" · ");
  }
  return target || (platform === "ios" ? "iOS" : platform === "web" ? "Web" : "");
}
