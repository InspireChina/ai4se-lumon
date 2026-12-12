import {
  AlertTriangle,
  Bot,
  ChevronLeft,
  ChevronRight,
  CheckCircle2,
  FolderGit2,
  FlaskConical,
  GitBranch,
  LayoutDashboard,
  Library,
  LoaderCircle,
  Puzzle,
  Rocket,
  ScanSearch,
  Settings,
  X,
} from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, dashboardApi } from "./api";
import { readNavigation, writeNavigation } from "./navigation";
import { AgentSettingsPage } from "../features/agent/AgentSettingsPage";
import { ChatHistoryPage } from "../features/agent/ChatHistoryPage";
import { AutoDeliveryPage } from "../features/delivery/AutoDeliveryPage";
import { AutoScanPage } from "../features/scan/AutoScanPage";
import { AutoTestPage } from "../features/autoTest/AutoTestPage";
import { CapabilitiesPage } from "../features/capabilities/CapabilitiesPage";
import { SkillsPage } from "../features/skills/SkillsPage";
import { FlowsPage } from "../features/flows/FlowsPage";
import { useAccent, Appearance } from "../features/settings/Appearance";
import { WorkspaceSettingsPanels, type SettingsSection } from "../features/settings/WorkspaceSettingsPanels";
import { WorkspaceOnboarding } from "../features/workspaces/WorkspaceOnboarding";
import { WorkspaceOverview } from "../features/workspaces/WorkspaceOverview";
import { RepositoriesPage } from "../features/workspaces/RepositoriesPage";
import { WorkspacePicker } from "../features/workspaces/WorkspacePicker";
import { resolveWorkspaceSelection } from "../features/workspaces/workspaceSelection";
import { LanguagePicker, useI18n, type Translator } from "../shared/i18n";
import type {
  AgentSettings,
  AgentSettingsUpdate,
  AutoTestSettings,
  SettingsUpdate,
  View,
  WorkspaceListItem,
  WorkspaceOverview as WorkspaceOverviewData,
  WorkspaceSettings,
} from "../shared/types";

function initialSection(): SettingsSection {
  switch (window.location.hash) {
    case "#auto-test-platforms":
    case "#auto-test-settings": return "auto-test";
    case "#auto-delivery-settings": return "auto-delivery";
    case "#auto-scan-settings": return "auto-scan";
    case "#agent-settings": return "agent";
    default: return "general";
  }
}

export function App(): React.JSX.Element {
  const { t } = useI18n();
  const appearance = useAccent();
  const [settingsSection, setSettingsSection] = useState(initialSection);
  const initialNavigation = readNavigation(window.location.search);
  const [workspaces, setWorkspaces] = useState<WorkspaceListItem[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(initialNavigation.workspaceId);
  const selectedWorkspace = useRef({ id: selectedId });
  if (selectedWorkspace.current.id !== selectedId) selectedWorkspace.current = { id: selectedId };
  const workspaceSelection = selectedWorkspace.current;
  const [view, setView] = useState<View>(initialNavigation.view);
  const [workflowId, setWorkflowId] = useState<string | undefined>();
  const [appVersion, setAppVersion] = useState<string | null>(null);
  const [overview, setOverview] = useState<WorkspaceOverviewData | null>(null);
  const [settings, setSettings] = useState<WorkspaceSettings | null>(null);
  const [agentSettings, setAgentSettings] = useState<AgentSettings | null>(null);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [settingsDirty, setSettingsDirty] = useState(false);
  const [agentSettingsDirty, setAgentSettingsDirty] = useState(false);
  const [flowsDirty, setFlowsDirty] = useState(false);
  const [capabilitiesDirty, setCapabilitiesDirty] = useState(false);
  const [repositoriesDirty, setRepositoriesDirty] = useState(false);
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const [addingWorkspace, setAddingWorkspace] = useState(false);
  const focusAutoTestSettings = useRef(false);
  const navigation = useRef<HTMLElement>(null);
  const workspaceSettingsVisible = view === "settings" && !loading && !addingWorkspace
    && workspaces.length > 0 && selectedId !== null && settings?.workspace_id === selectedId;
  const hasUnsavedWorkspaceChanges = settingsDirty || agentSettingsDirty || flowsDirty || capabilitiesDirty || repositoriesDirty;
  const viewLabels: Record<View, string> = {
    overview: t("app.overview"),
    settings: t("app.settings"),
    repositories: t("app.repositories"),
    agent: t("app.agentSettings"),
    "auto-delivery": t("app.autoDelivery"),
    "auto-scan": t("app.autoScan"),
    "auto-test": t("app.autoTest"),
    flows: t("app.flows"),
    capabilities: t("app.capabilities"),
    skills: t("app.skills"),
  };

  const refreshWorkspaces = useCallback(async (): Promise<WorkspaceListItem[]> => {
    const next = await dashboardApi.listWorkspaces();
    setWorkspaces(next);
    setSelectedId((current) => resolveWorkspaceSelection(current, initialNavigation.workspaceId, next));
    return next;
  }, [initialNavigation.workspaceId]);

  useEffect(() => {
    void Promise.all([refreshWorkspaces(), dashboardApi.getBootstrap(), dashboardApi.getAgentSettings()])
      .then(([, bootstrap, nextAgentSettings]) => {
        setAppVersion(bootstrap.version);
        setAgentSettings(nextAgentSettings);
      })
      .catch((reason: unknown) => setError(messageFor(reason, t)))
      .finally(() => setLoading(false));
  }, [refreshWorkspaces, t]);

  useEffect(() => {
    if (!selectedId) {
      setOverview(null);
      setSettings(null);
      return;
    }
    let cancelled = false;
    setRefreshing(true);
    setError(null);
    dashboardApi.getSettings(selectedId)
      .then((nextSettings) => {
        if (cancelled) return;
        setSettings(nextSettings);
      })
      .catch((reason: unknown) => { if (!cancelled) setError(messageFor(reason, t)); })
      .finally(() => { if (!cancelled) setRefreshing(false); });
    return () => { cancelled = true; };
  }, [selectedId, t]);

  useEffect(() => {
    if (!selectedId || (view !== "overview" && view !== "repositories")) return;
    let cancelled = false;
    void dashboardApi.getOverview(selectedId)
      .then((nextOverview) => { if (!cancelled) setOverview(nextOverview); })
      .catch((reason: unknown) => { if (!cancelled) setError(messageFor(reason, t)); });
    return () => { cancelled = true; };
  }, [selectedId, view, t]);

  useEffect(() => {
    const nav = navigation.current;
    const active = nav?.querySelector<HTMLElement>('[aria-current="page"]');
    if (nav && active && nav.scrollWidth > nav.clientWidth) {
      nav.scrollLeft = active.offsetLeft - (nav.clientWidth - active.offsetWidth) / 2;
    }
  }, [view, loading, addingWorkspace, t]);

  useEffect(() => {
    const section = view === "settings" && settingsSection !== "general" ? "#" + settingsSection + "-settings" : "";
    window.history.replaceState(null, "", writeNavigation({ workspaceId: selectedId, view }) + section);
  }, [selectedId, view, settingsSection]);

  useEffect(() => {
    if (!workspaceSettingsVisible || !focusAutoTestSettings.current) return;
    document.getElementById("auto-test-settings")?.focus({ preventScroll: true });
    focusAutoTestSettings.current = false;
  }, [workspaceSettingsVisible]);

  useEffect(() => {
    if (!notice) return;
    const timer = window.setTimeout(() => setNotice(null), 3500);
    return () => window.clearTimeout(timer);
  }, [notice]);

  function changeWorkspace(nextId: string): void {
    if (
      hasUnsavedWorkspaceChanges
      && !window.confirm(t("app.unsavedWorkspaceConfirm"))
    ) return;
    setSettingsDirty(false);
    setAgentSettingsDirty(false);
    setFlowsDirty(false);
    setCapabilitiesDirty(false);
    setRepositoriesDirty(false);
    setWorkflowId(undefined);
    setOverview(null);
    setSettings(null);
    setSelectedId(nextId);
  }

  function startAddingWorkspace(): void {
    if (hasUnsavedWorkspaceChanges && !window.confirm(t("app.unsavedWorkspaceConfirm"))) return;
    setError(null);
    setAddingWorkspace(true);
  }

  function cancelAddingWorkspace(): void {
    setError(null);
    setAddingWorkspace(false);
  }

  function changeView(nextView: View, section: SettingsSection = "general"): void {
    if (nextView === view) return;
    const currentViewDirty = view === "settings"
      ? settingsDirty || agentSettingsDirty
        : view === "flows"
          ? flowsDirty
          : view === "capabilities"
            ? capabilitiesDirty
          : view === "repositories"
            ? repositoriesDirty
            : false;
    if (currentViewDirty && !window.confirm(t("app.unsavedViewConfirm"))) return;
    setSettingsDirty(false);
    setAgentSettingsDirty(false);
    setFlowsDirty(false);
    setCapabilitiesDirty(false);
    setRepositoriesDirty(false);
    setSettingsSection(section);
    setView(nextView);
  }

  function openWorkflow(flowId: string): void {
    setWorkflowId(flowId);
    changeView("flows");
  }

  async function handleOnboardingReady(workspace: WorkspaceListItem, nextView: "overview" | "settings" = "overview"): Promise<void> {
    try {
      setWorkspaces(await dashboardApi.listWorkspaces());
      setSelectedId(workspace.workspace_id);
      setView(nextView);
      setAddingWorkspace(false);
      setSettingsDirty(false);
      setAgentSettingsDirty(false);
      setFlowsDirty(false);
      setCapabilitiesDirty(false);
      setRepositoriesDirty(false);
      setWorkflowId(undefined);
      setNotice(t("app.workspaceReady", { name: workspace.name }));
      setError(null);
    } catch (reason) {
      setError(messageFor(reason, t));
    }
  }

  async function saveSettings(update: SettingsUpdate): Promise<boolean> {
    if (!selectedId || selectedWorkspace.current !== workspaceSelection) return false;
    try {
      const saved = await dashboardApi.updateSettings(selectedId, update);
      if (selectedWorkspace.current === workspaceSelection) {
        setSettings(saved);
        setNotice(t("app.settingsSaved"));
        setError(null);
      }
      return true;
    } catch (reason) {
      if (selectedWorkspace.current === workspaceSelection) setError(messageFor(reason, t));
      return false;
    }
  }

  async function saveAutoTestSettings(update: Partial<AutoTestSettings>): Promise<AutoTestSettings | undefined> {
    if (!selectedId || selectedWorkspace.current !== workspaceSelection) return;
    // The active Auto Test form shows any save error, including inside a modal.
    setNotice(null);
    const saved = await dashboardApi.saveAutoTestSettings(selectedId, update);
    if (selectedWorkspace.current === workspaceSelection) {
      setNotice(t("app.settingsSaved"));
      setError(null);
    }
    return saved;
  }

  async function saveAgentSettings(update: AgentSettingsUpdate): Promise<boolean> {
    try {
      const saved = await dashboardApi.updateAgentSettings(update);
      setAgentSettings(saved);
      setNotice(t("app.agentSettingsSaved"));
      setError(null);
      return true;
    } catch (reason) {
      setError(messageFor(reason, t));
      return false;
    }
  }

  async function testSettings(url?: string): Promise<void> {
    if (!selectedId) return;
    try {
      const result = await dashboardApi.testFeishu(selectedId, url);
      setNotice(result.success ? t("settings.testSuccess") : result.detail);
      setError(null);
    } catch (reason) {
      setError(messageFor(reason, t));
    }
  }

  async function refreshCurrent(): Promise<void> {
    if (!selectedId || selectedWorkspace.current !== workspaceSelection) return;
    setRefreshing(true);
    try {
      const [nextOverview, nextSettings, nextAgentSettings] = await Promise.all([
        dashboardApi.getOverview(selectedId),
        dashboardApi.getSettings(selectedId),
        dashboardApi.getAgentSettings(),
      ]);
      if (selectedWorkspace.current !== workspaceSelection) return;
      setOverview(nextOverview);
      setSettings(nextSettings);
      setAgentSettings(nextAgentSettings);
      setNotice(t("app.workspaceRefreshed"));
    } catch (reason) {
      if (selectedWorkspace.current === workspaceSelection) setError(messageFor(reason, t));
    } finally {
      if (selectedWorkspace.current === workspaceSelection) setRefreshing(false);
    }
  }

  if (loading) return <div className="loading-screen"><LoaderCircle className="spin" size={25} /><span>{t("app.loading")}</span></div>;
  if (workspaces.length === 0 || addingWorkspace) {
    return <><WorkspaceOnboarding onReady={(workspace, nextView) => void handleOnboardingReady(workspace, nextView)} onError={setError} onCancel={workspaces.length > 0 ? cancelAddingWorkspace : undefined} />{error && <Notice type="error" message={error} closeLabel={t("app.close")} />}</>;
  }

  return (
    <div className={`app-shell${sidebarCollapsed ? " sidebar-is-collapsed" : ""}`}>
      <aside className="sidebar" id="dashboard-navigation">
        <div className="brand-lockup">
          <div className="brand-lockup-main">
            <img className="brand-logo" src="/lumon-mark.png" alt={t("app.brandAlt")} />
            <div className="brand-copy">
              <strong>Lumon</strong>
              <small>{t("app.slogan")}</small>
            </div>
          </div>
        </div>
        <nav ref={navigation} className="side-nav" aria-label={t("app.dashboardSections")}>
          <p className="nav-group-label">{t("app.workspaceGroup")}</p>
          <button className={view === "overview" ? "active" : ""} title={viewLabels.overview} aria-label={viewLabels.overview} aria-current={view === "overview" ? "page" : undefined} type="button" onClick={() => changeView("overview")}><LayoutDashboard size={17} /><span>{viewLabels.overview}</span></button>
          <button className={view === "settings" ? "active" : ""} title={viewLabels.settings} aria-label={viewLabels.settings} aria-current={view === "settings" ? "page" : undefined} type="button" onClick={() => changeView("settings")}><Settings size={17} /><span>{viewLabels.settings}</span></button>
          <button className={view === "repositories" ? "active" : ""} title={viewLabels.repositories} aria-label={viewLabels.repositories} aria-current={view === "repositories" ? "page" : undefined} type="button" onClick={() => changeView("repositories")}><FolderGit2 size={17} /><span>{viewLabels.repositories}</span></button>
          <button className={view === "agent" ? "active" : ""} title={viewLabels.agent} aria-label={viewLabels.agent} aria-current={view === "agent" ? "page" : undefined} type="button" onClick={() => changeView("agent")}><Bot size={17} /><span>{viewLabels.agent}</span></button>
          <p className="nav-group-label">{t("app.automationGroup")}</p>
          <button className={view === "auto-delivery" ? "active" : ""} title={viewLabels["auto-delivery"]} aria-label={viewLabels["auto-delivery"]} aria-current={view === "auto-delivery" ? "page" : undefined} type="button" onClick={() => changeView("auto-delivery")}><Rocket size={17} /><span>{viewLabels["auto-delivery"]}</span></button>
          <button className={view === "auto-scan" ? "active" : ""} title={viewLabels["auto-scan"]} aria-label={viewLabels["auto-scan"]} aria-current={view === "auto-scan" ? "page" : undefined} type="button" onClick={() => changeView("auto-scan")}><ScanSearch size={17} /><span>{viewLabels["auto-scan"]}</span></button>
          <button className={view === "auto-test" ? "active" : ""} title={viewLabels["auto-test"]} aria-label={viewLabels["auto-test"]} aria-current={view === "auto-test" ? "page" : undefined} type="button" onClick={() => changeView("auto-test")}><FlaskConical size={17} /><span>{viewLabels["auto-test"]}</span></button>
          <p className="nav-group-label">{t("app.libraryGroup")}</p>
          <button className={view === "flows" ? "active" : ""} title={viewLabels.flows} aria-label={viewLabels.flows} aria-current={view === "flows" ? "page" : undefined} type="button" onClick={() => changeView("flows")}><GitBranch size={17} /><span>{viewLabels.flows}</span></button>
          <button className={view === "capabilities" ? "active" : ""} title={viewLabels.capabilities} aria-label={viewLabels.capabilities} aria-current={view === "capabilities" ? "page" : undefined} type="button" onClick={() => changeView("capabilities")}><Puzzle size={17} /><span>{viewLabels.capabilities}</span></button>
          <button className={view === "skills" ? "active" : ""} title={viewLabels.skills} aria-label={viewLabels.skills} aria-current={view === "skills" ? "page" : undefined} type="button" onClick={() => changeView("skills")}><Library size={17} /><span>{viewLabels.skills}</span></button>
        </nav>
        <div className="sidebar-footer">
          <img className="company-logo" src="/inspire-group-logo-white.png" alt={t("app.companyLogoAlt")} />
          <span className="sidebar-version">v{appVersion ?? "—"}</span>
        </div>
      </aside>
      <button
        className="sidebar-toggle"
        type="button"
        onClick={() => setSidebarCollapsed((value) => !value)}
        aria-expanded={!sidebarCollapsed}
        aria-controls="dashboard-navigation"
        aria-label={sidebarCollapsed ? t("app.expandNavigation") : t("app.collapseNavigation")}
        title={sidebarCollapsed ? t("app.expandNavigation") : t("app.collapseNavigation")}
      ><ChevronLeft size={15} aria-hidden="true" /></button>

      <div className="main-shell">
        <header className="topbar">
          <div className="topbar-page"><span>{t("app.workspaceConsole")}</span><ChevronRight size={14} aria-hidden="true" /><strong>{viewLabels[view]}</strong></div>
          <div className="topbar-actions">
            <LanguagePicker />
            <div className="topbar-context">
              <WorkspacePicker workspaces={workspaces} selectedId={selectedId} onChange={changeWorkspace} onAdd={startAddingWorkspace} />
            </div>
          </div>
        </header>
        {error && <Notice type="error" message={error} onClose={() => setError(null)} closeLabel={t("app.close")} />}
        <main className="content-area">
          {selectedId && view === "overview" && overview?.workspace_id === selectedId && <WorkspaceOverview key={selectedId} overview={overview} settings={settings} agentSettings={agentSettings} onNavigate={changeView} onOpenWorkflow={openWorkflow} onRefresh={() => void refreshCurrent()} refreshing={refreshing} />}
          {selectedId && view === "repositories" && overview?.workspace_id === selectedId && <RepositoriesPage key={selectedId} overview={overview} onRefresh={refreshCurrent} onDirtyChange={setRepositoriesDirty} onNotice={(message) => { if (selectedWorkspace.current === workspaceSelection) setNotice(message); }} />}
          {selectedId && view === "repositories" && overview?.workspace_id !== selectedId && !error && <div className="loading-inline"><LoaderCircle className="spin" size={22} />{t("app.readingWorkspace")}</div>}
          {selectedId && view === "settings" && settings?.workspace_id === selectedId && <div className="page-stack settings-home">
            <WorkspaceSettingsPanels key={`workspace-settings-${selectedId}`} settings={settings} onSave={saveSettings} onSaveAutoTest={saveAutoTestSettings}
              onTest={testSettings} onDirtyChange={setSettingsDirty} onError={setError}
              section={settingsSection} onSelect={setSettingsSection} agentDirty={agentSettingsDirty}
              appearance={<Appearance {...appearance} />}>
              {agentSettings && <AgentSettingsPage key={selectedId} workspaceId={selectedId ?? undefined} settings={agentSettings} workspaces={workspaces} onSave={saveAgentSettings} onDirtyChange={setAgentSettingsDirty} />}
            </WorkspaceSettingsPanels>
          </div>}
          {selectedId && view === "agent" && <ChatHistoryPage key={selectedId} workspaceId={selectedId} />}
          {selectedId && view === "auto-delivery" && <AutoDeliveryPage key={selectedId} workspaceId={selectedId} onSettings={() => changeView("settings", "auto-delivery")} onError={setError} />}
          {selectedId && view === "auto-scan" && <AutoScanPage key={selectedId} workspaceId={selectedId} onSettings={() => changeView("settings", "auto-scan")} onError={setError} />}
          {selectedId && view === "auto-test" && <AutoTestPage key={selectedId} workspaceId={selectedId}
            onSettings={() => { focusAutoTestSettings.current = true; changeView("settings", "auto-test"); }} onError={setError} />}
          {selectedId && view === "flows" && <FlowsPage workspaceId={selectedId} initialDocumentId={workflowId} onDirtyChange={setFlowsDirty} onNotice={setNotice} onError={setError} />}
          {selectedId && view === "capabilities" && <CapabilitiesPage workspaceId={selectedId} onDirtyChange={setCapabilitiesDirty} onNotice={setNotice} onError={setError} />}
          {selectedId && view === "skills" && <SkillsPage key={selectedId} workspaceId={selectedId} />}
          {selectedId && refreshing && !overview && !settings && <div className="loading-inline"><LoaderCircle className="spin" size={22} />{t("app.readingWorkspace")}</div>}
        </main>
      </div>
      {notice && <Notice type="success" message={notice} />}
    </div>
  );
}

function Notice({ type, message, onClose, closeLabel }: { type: "success" | "error"; message: string; onClose?: () => void; closeLabel?: string }): React.JSX.Element {
  const Icon = type === "success" ? CheckCircle2 : AlertTriangle;
  return <div className={`notice notice-${type}`} role={type === "error" ? "alert" : "status"}>
    <Icon size={16} />
    <span>{message.trimEnd().replace(/[.。]+$/u, "")}</span>
    {onClose && <button className="notice-close" type="button" onClick={onClose} aria-label={closeLabel}><X size={15} /></button>}
  </div>;
}

function messageFor(reason: unknown, t: Translator): string {
  if (reason instanceof ApiError) return reason.message;
  return reason instanceof Error ? reason.message : t("app.dashboardRequestFailed");
}
