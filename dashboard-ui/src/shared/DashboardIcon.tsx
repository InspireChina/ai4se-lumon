import {
  BookOpenCheck, createLucideIcon, FlaskConical, FolderGit2, GitBranch, KeyRound, Layers,
  LayoutDashboard, Monitor, MonitorCheck, Plug, Puzzle, Rocket, ScanSearch, Server, Settings,
} from "lucide-react";
import "./DashboardIcon.css";

// Keep the custom marks on Lucide's 24px grid so they also work as inline controls.
const shade = { fill: "currentColor", fillOpacity: "0.16" };

const Jira = createLucideIcon("Jira", [
  ["path", { key: "top", d: "M11.3 2.4h8.3a2 2 0 0 1 2 2v8.3a4.3 4.3 0 0 1-4.3-4.3V6.7h-1.7a4.3 4.3 0 0 1-4.3-4.3Z" }],
  ["path", { key: "middle", d: "M6.7 7h8.4a2 2 0 0 1 2 2v8.3a4.3 4.3 0 0 1-4.3-4.3v-1.7H11A4.3 4.3 0 0 1 6.7 7Z" }],
  ["path", { key: "bottom", d: "M2.2 11.6h8.3a2 2 0 0 1 2 2V22a4.3 4.3 0 0 1-4.3-4.3v-1.8H6.5a4.3 4.3 0 0 1-4.3-4.3Z" }],
]);

const WorkspaceMap = createLucideIcon("WorkspaceMap", [
  ["rect", { key: "workspace", x: "8.5", y: "2.6", width: "7", height: "5.7", rx: "1.45" }],
  ["path", { key: "links", fill: "none", d: "M12 8.4v7.4m-7.7.1v-2.7c0-.7.5-1.2 1.2-1.2h13c.7 0 1.2.5 1.2 1.2v2.7" }],
  ["rect", { key: "left", x: "1.7", y: "16", width: "5.2", height: "5.1", rx: "1.3" }],
  ["rect", { key: "middle", x: "9.4", y: "16", width: "5.2", height: "5.1", rx: "1.3" }],
  ["rect", { key: "right", x: "17.1", y: "16", width: "5.2", height: "5.1", rx: "1.3" }],
]);

const WorkflowSteps = createLucideIcon("WorkflowSteps", [
  ["rect", { key: "first", x: "2.2", y: "3", width: "7.8", height: "6.4", rx: "1.7", ...shade }],
  ["rect", { key: "next", x: "14", y: "14.7", width: "7.8", height: "6.3", rx: "1.7", ...shade }],
  ["path", { key: "arrow", fill: "none", d: "M6 9.5v5.9a2.4 2.4 0 0 0 2.4 2.4h2.4m-2.2-2.4 2.4 2.4-2.4 2.4" }],
]);

const Agent = createLucideIcon("Agent", [
  ["rect", { key: "face", x: "3", y: "6.4", width: "18", height: "14.2", rx: "4", ...shade }],
  ["path", { key: "details", fill: "none", d: "M12 6V2.7m-1.4 0h2.8M1.2 12v3m21.6-3v3m-14-3.6v2.5m6.4-2.5v2.5M10 17.1q2 1.2 4 0" }],
]);

const Ios = createLucideIcon("Ios", [
  ["rect", { key: "phone", x: "5.3", y: "1.9", width: "13.4", height: "20.2", rx: "2.8", ...shade }],
  ["path", { key: "bars", strokeWidth: "1.6", d: "M10.2 4.7h3.6M10 19.3h4" }],
]);

const Android = createLucideIcon("Android", [
  ["path", { key: "head", d: "M3 13.7a9 9 0 0 1 18 0v1H3Z", ...shade }],
  ["path", { key: "body", fill: "none", d: "m7.1 6.2-1.8-3m11.6 3 1.8-3M3 18h18m-13 0v3m8-3v3" }],
  ["path", { key: "eyes", strokeWidth: "2.25", d: "M8.4 10.5h.04m7.12 0h.04" }],
]);

const Docker = createLucideIcon("Docker", [
  ["path", { key: "stack", d: "M3 10V6.7h11.7V10m-4-3.3V3.5h4v3.2M6.9 6.8v3.1", ...shade }],
  ["path", { key: "containers", d: "M2 10h16.3v3.4H2zM6 10v3.4M10 10v3.4m4-3.4v3.4", ...shade }],
  ["path", { key: "hull", d: "M1.6 13.4h16.6c2.3 0 3.9-1.5 4-2.6.5 6-4.8 9.5-11.3 9.5-5.4 0-8.4-2.4-9.3-6.9Z", ...shade }],
]);

const Feishu = createLucideIcon("Feishu", [
  ["path", { key: "wing", d: "M2 4.2c4.2.1 8.6 1.1 12 3.8l-4.6 4.5C6 11.1 3.1 8.2 2 4.2Z" }],
  ["path", { key: "tail", d: "M2 11.1q3.6 3.1 8.6 2.5l-4.2 3.1C4.1 15.5 2.8 13.9 2 11.1Z" }],
  ["path", { key: "body", d: "M3.7 19.7c5.8-2.6 10.5-7.4 13.4-12.8 1.6-2.8 3.5-3.1 5.1-.9l-1.9 1.3c-2 7.9-7.7 14.3-16.6 12.4Z" }],
]);

const Trace = createLucideIcon("Trace", [
  ["path", { key: "links", fill: "none", d: "M4 5v11.4a2 2 0 0 0 2 2h2M4 11h4" }],
  ["rect", { key: "root", x: "3", y: "2.4", width: "18", height: "4", rx: "1.4" }],
  ["rect", { key: "first", x: "9", y: "9", width: "9", height: "4", rx: "1.3" }],
  ["rect", { key: "second", x: "9", y: "16.4", width: "12", height: "4", rx: "1.3" }],
]);

export const dashboardIcons = {
  overview: LayoutDashboard, settings: Settings, repositories: FolderGit2, agent: Agent,
  "auto-delivery": Rocket, "auto-scan": ScanSearch, "auto-test": FlaskConical,
  flows: WorkflowSteps, capabilities: Puzzle, skills: BookOpenCheck,
  workspace: Layers, map: WorkspaceMap, branch: GitBranch,
  jira: Jira, feishu: Feishu, mcp: Plug, langfuse: Trace, environment: MonitorCheck,
  web: Monitor, ios: Ios, android: Android, backend: Server, docker: Docker, accounts: KeyRound,
};

type IconName = keyof typeof dashboardIcons;

export function DashboardIcon({ name, size = 18 }: { name: IconName; size?: number }) {
  const Icon = dashboardIcons[name];
  return <Icon size={size} aria-hidden="true" />;
}

export function IconTile({ name, className = "" }: { name: IconName; className?: string }) {
  return <span className={`icon-tile ${className}`.trim()} data-icon={name} aria-hidden="true">
    <DashboardIcon name={name} />
  </span>;
}
