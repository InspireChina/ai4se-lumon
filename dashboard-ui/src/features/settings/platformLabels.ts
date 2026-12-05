import type { Locale } from "../../shared/i18n";

const en = {
  title: "Test platforms", add: "Add platform", edit: "Edit platform", app: "Application name",
  platform: "Platform", repo: "Workspace repository", selectRepo: "Select a repository", envs: "Environments", addEnv: "Add environment",
  envName: "Environment name", kind: "Type", description: "Description", makeDefault: "Set as default",
  default: "Default", launch: "Startup command", account: "Login profile", guest: "No login",
  addAccount: "Add login profile", profileName: "Profile name", manage: "Manage profiles", remove: "Remove", cancel: "Cancel",
  username: "Username", loginPassword: "Password (optional)", savedPassword: "Saved password",
  loginProfiles: "Login profiles", defaultLogin: "Default login", addProfile: "Add profile",
  noProfiles: "No login profiles",
  save: "Save", savePlatforms: "Save platform settings", saving: "Saving…", revert: "Discard changes", duplicate: "Use a distinct name for each item.",
  development: "Development", test: "Test", staging: "Staging", uat: "User acceptance",
  required: "Complete the required fields",
};
export type PlatformLabels = typeof en;

const zhTW: PlatformLabels = {
  title: "測試平台", add: "新增平台", edit: "編輯平台", app: "應用名稱", platform: "平台", repo: "工作區儲存庫",
  selectRepo: "選擇儲存庫", envs: "環境", addEnv: "新增環境", envName: "環境名稱", kind: "類型", description: "用途說明", makeDefault: "設為預設",
  default: "預設", launch: "啟動命令", account: "登入帳號", guest: "免登入", addAccount: "新增登入設定檔",
  profileName: "設定檔名稱", manage: "管理設定檔", remove: "移除",
  username: "帳號", loginPassword: "密碼（選填）", savedPassword: "已儲存密碼",
  loginProfiles: "登入設定檔", defaultLogin: "預設登入帳號", addProfile: "新增設定檔",
  noProfiles: "沒有登入設定檔",
  cancel: "取消", save: "儲存", savePlatforms: "儲存平台設定", saving: "儲存中…", revert: "還原變更", duplicate: "請使用不同的名稱",
  development: "開發", test: "測試",
  staging: "預備發布", uat: "使用者驗收", required: "請完成必填欄位",
};
const zhCN: PlatformLabels = {
  title: "测试平台", add: "添加平台", edit: "编辑平台", app: "应用名称", platform: "平台", repo: "工作区仓库",
  selectRepo: "选择仓库", envs: "环境", addEnv: "添加环境", envName: "环境名称", kind: "类型", description: "用途说明", makeDefault: "设为默认",
  default: "默认", launch: "启动命令", account: "登录账号", guest: "免登录", addAccount: "添加登录配置",
  profileName: "配置名称", manage: "管理配置", remove: "移除",
  username: "账号", loginPassword: "密码（选填）", savedPassword: "已保存密码",
  loginProfiles: "登录配置", defaultLogin: "默认登录账号", addProfile: "添加配置",
  noProfiles: "没有登录配置",
  cancel: "取消", save: "保存", savePlatforms: "保存平台配置", saving: "保存中…", revert: "还原更改", duplicate: "请使用不同的名称",
  development: "开发", test: "测试",
  staging: "预发布", uat: "用户验收", required: "请完成必填字段",
};
export const platformLabels: Record<Locale, PlatformLabels> = { en, "zh-TW": zhTW, "zh-CN": zhCN };
