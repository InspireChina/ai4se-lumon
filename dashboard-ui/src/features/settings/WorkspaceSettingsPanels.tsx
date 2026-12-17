import { SlidersHorizontal } from "lucide-react";
import { SectionTabs } from "../../shared/SectionTabs";
import { useEffect, useRef, useState } from "react";
import { ApiError, dashboardApi } from "../../app/api";
import { dashboardIcons } from "../../shared/DashboardIcon";
import { useI18n } from "../../shared/i18n";
import type { AutoTestSettings, SettingsUpdate, WorkspaceSettings } from "../../shared/types";
import { AutoDeliverySettingsPanel } from "./AutoDeliverySettingsPanel";
import { AutoScanSettingsPanel } from "./AutoScanSettingsPanel";
import { useJiraColumns } from "./jiraColumns";
import { AutoTestPlatforms } from "./AutoTestPlatforms";
import { AutoTestSettingsPanel } from "./AutoTestSettingsPanel";
import { EnvironmentChecksPanel } from "./EnvironmentChecksPanel";
import { JiraSettingsPanel } from "./JiraSettingsPanel";
import { SettingsPage } from "./SettingsPage";

export type SettingsSection = "general" | "auto-test" | "auto-delivery" | "auto-scan" | "agent";

export function WorkspaceSettingsPanels({
  settings, onSave, onSaveAutoTest, onTest, onDirtyChange, onError, section, onSelect, agentDirty, children,
}: {
  section: SettingsSection;
  onSelect: (section: SettingsSection) => void;
  agentDirty: boolean;
  children: React.ReactNode;
  settings: WorkspaceSettings;
  onSave: (update: SettingsUpdate) => Promise<boolean>;
  onSaveAutoTest: (update: Partial<AutoTestSettings>) => Promise<AutoTestSettings | undefined>;
  onTest: (url?: string) => Promise<void>;
  onDirtyChange: (dirty: boolean) => void;
  onError: (error: string | null) => void;
}): React.JSX.Element {
  const { t } = useI18n();
  const [tests, setTests] = useState<AutoTestSettings>();
  const [webhookDirty, setWebhookDirty] = useState(false);
  const [jiraDirty, setJiraDirty] = useState(false);
  const [deliveryDirty, setDeliveryDirty] = useState(false);
  const [scanDirty, setScanDirty] = useState(false);
  const [testDirty, setTestDirty] = useState(false);
  const [platformDirty, setPlatformDirty] = useState(false);
  const board = useJiraColumns(settings.workspace_id,
    settings.jira?.site ?? tests?.jira_site ?? "", settings.jira?.project ?? tests?.jira_project ?? "");
  const pendingSave = useRef(Promise.resolve(true));
  const dirty = webhookDirty || jiraDirty || deliveryDirty || scanDirty || testDirty || platformDirty;

  useEffect(() => { onDirtyChange(dirty); }, [dirty, onDirtyChange]);
  useEffect(() => {
    let current = true;
    void dashboardApi.autoTestSettings(settings.workspace_id).then((next) => {
      if (current) setTests(next);
    }).catch((error: unknown) => {
      if (current) onError(error instanceof ApiError ? error.message : t("app.dashboardRequestFailed"));
    });
    return () => { current = false; };
  }, [settings.workspace_id, onError, t]);

  function saveInOrder(write: () => Promise<boolean>): Promise<boolean> {
    // Both settings endpoints write the same Workspace profile.
    const next = pendingSave.current.then(write, write);
    pendingSave.current = next;
    return next;
  }

  function saveSettings(update: SettingsUpdate): Promise<boolean> {
    return saveInOrder(() => onSave(update));
  }

  function saveAutoTest(update: Partial<AutoTestSettings>): Promise<boolean> {
    return saveInOrder(async () => {
      const next = await onSaveAutoTest(update);
      if (!next) return false;
      setTests(next);
      return true;
    });
  }

  return <>
    <div className="page-heading">
      <h1>{t("settings.title")}</h1>
      {(dirty || agentDirty) && <span className="unsaved-label">{t("settings.unsaved")}</span>}
    </div>
    <SectionTabs<SettingsSection> label={t("settings.title")} selected={section} onChange={onSelect} items={[
      {
        id: "general", label: t("settings.general"), icon: SlidersHorizontal, dirty: webhookDirty || jiraDirty || platformDirty,
        content: <>
          <EnvironmentChecksPanel visible={section === "general"} />
          <SettingsPage settings={settings} onSave={saveSettings} onTest={onTest} onDirtyChange={setWebhookDirty} />
          <JiraSettingsPanel workspaceId={settings.workspace_id} settings={settings.jira} onSave={saveSettings}
            onDirtyChange={setJiraDirty} />
        </>,
      },
      {
        id: "auto-delivery", label: t("app.autoDelivery"), icon: dashboardIcons["auto-delivery"], dirty: deliveryDirty || platformDirty,
        content: <AutoDeliverySettingsPanel board={board} settings={settings} onSave={saveSettings} onDirtyChange={setDeliveryDirty} />,
      },
      {
        id: "auto-scan", label: t("app.autoScan"), icon: dashboardIcons["auto-scan"], dirty: scanDirty,
        content: <AutoScanSettingsPanel settings={settings} onSave={saveSettings} onDirtyChange={setScanDirty} />,
      },
      {
        id: "auto-test", label: t("app.autoTest"), icon: dashboardIcons["auto-test"], dirty: testDirty || platformDirty,
        content: <AutoTestSettingsPanel workspaceId={settings.workspace_id} board={board} settings={tests}
          onSave={saveAutoTest} onDirtyChange={setTestDirty} />,
      },
      { id: "agent", label: t("app.agentSettings"), icon: dashboardIcons.agent, dirty: agentDirty, content: children },
    ]} />
    {tests && <div className="panel settings-panel auto-test-settings-panel shared-platforms"
      hidden={section !== "auto-delivery" && section !== "auto-test" && section !== "general"}>
      <AutoTestPlatforms profiles={tests.platforms ?? []} version={tests.platforms_version}
        repositories={tests.registered_repositories ?? []} onDirtyChange={setPlatformDirty}
        onSave={(platforms, platforms_version) => saveAutoTest({ platforms, platforms_version })} />
    </div>}
  </>;
}
