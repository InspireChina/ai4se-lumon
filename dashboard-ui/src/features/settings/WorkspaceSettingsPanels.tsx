import { SlidersHorizontal } from "lucide-react";
import { SectionTabs } from "../../shared/SectionTabs";
import { useEffect, useRef, useState } from "react";
import { ApiError, dashboardApi } from "../../app/api";
import { dashboardIcons, IconTile } from "../../shared/DashboardIcon";
import { useI18n } from "../../shared/i18n";
import type { AutoTestSettings, SettingsUpdate, WorkspaceSettings } from "../../shared/types";
import { AutoDeliverySettingsPanel } from "./AutoDeliverySettingsPanel";
import { AutoScanSettingsPanel } from "./AutoScanSettingsPanel";
import { useJiraColumns } from "./jiraColumns";
import { AutoTestPlatforms } from "./AutoTestPlatforms";
import { AutoTestSettingsPanel } from "./AutoTestSettingsPanel";
import { EnvironmentChecksPanel, type TwgStatus } from "./EnvironmentChecksPanel";
import { JiraSettingsPanel } from "./JiraSettingsPanel";
import "./jiraAccess.css";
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
  const [twg, setTwg] = useState<TwgStatus>("checking");
  const jira = settings.jira?.configured ? settings.jira : undefined;
  const focusTarget = useRef<string | null>(null);
  useEffect(() => {
    if (section !== "general" || !focusTarget.current) return;
    const target = document.getElementById(focusTarget.current) ?? document.querySelector<HTMLButtonElement>(".setup-panel button");
    target?.focus();
    target?.scrollIntoView?.({ block: "center" });
    focusTarget.current = null;
  }, [section]);

  function openGeneral(id: string) {
    focusTarget.current = id;
    onSelect("general");
  }

  const twgMessage = {
    checking: t("setup.checking"), ready: "", needs_login: t("settings.twgLogin"),
    missing: t("settings.twgMissing"), error: t("settings.twgError"), incompatible: t("settings.twgError"),
  }[twg];
  const board = useJiraColumns(settings.workspace_id, jira?.site ?? "", jira?.project ?? "", twg === "ready");
  const jiraAccess = <div className="panel jira-access">
    <IconTile name="jira" />
    <div>
      <strong>{t("settings.sharedJira")}</strong>
      {jira && <span> · {jira.project} · {jira.site}</span>}
      {!jira && <p>{t("settings.needJira")}</p>}
      {twgMessage && <p role="status">{twgMessage}</p>}
      {jiraDirty && <p>{t("settings.jiraDraft")}</p>}
      {section === "auto-scan" && !board.configured && <p>{t("settings.scanScope")}</p>}
    </div>
    <div className="jira-actions">
      {twg !== "ready" && twg !== "checking" &&
        <button type="button" className="button button-secondary" onClick={() => openGeneral("setup-twg")}>{t("settings.fixTwg")}</button>}
      <button type="button" className="button button-secondary" onClick={() => openGeneral("jira-site")}>{t("settings.editJira")}</button>
    </div>
  </div>;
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
          <EnvironmentChecksPanel visible={section !== "agent"} onTwgChange={setTwg} />
          <SettingsPage settings={settings} onSave={saveSettings} onTest={onTest} onDirtyChange={setWebhookDirty} />
          <JiraSettingsPanel workspaceId={settings.workspace_id} settings={settings.jira} onSave={saveSettings}
            onDirtyChange={setJiraDirty} />
        </>,
      },
      {
        id: "auto-delivery", label: t("app.autoDelivery"), icon: dashboardIcons["auto-delivery"], dirty: deliveryDirty || platformDirty,
        content: <>{jiraAccess}<AutoDeliverySettingsPanel board={board} settings={settings} onSave={saveSettings} onDirtyChange={setDeliveryDirty} /></>,
      },
      {
        id: "auto-scan", label: t("app.autoScan"), icon: dashboardIcons["auto-scan"], dirty: scanDirty,
        content: <>{jiraAccess}<AutoScanSettingsPanel twgReady={twg === "ready"} settings={settings} onSave={saveSettings} onDirtyChange={setScanDirty} /></>,
      },
      {
        id: "auto-test", label: t("app.autoTest"), icon: dashboardIcons["auto-test"], dirty: testDirty || platformDirty,
        content: <>{jiraAccess}<AutoTestSettingsPanel workspaceId={settings.workspace_id} board={board} settings={tests}
          onSave={saveAutoTest} onDirtyChange={setTestDirty} /></>,
      },
      { id: "agent", label: t("app.agentSettings"), icon: dashboardIcons.agent, dirty: agentDirty, content: children },
    ]} />
    {tests && <div className="panel settings-panel auto-test-settings-panel shared-platforms"
      hidden={section !== "auto-delivery" && section !== "auto-test" && section !== "general"}>
      <AutoTestPlatforms profiles={tests.platforms ?? []} version={tests.platforms_version} previews={tests.fetch_url_previews}
        repositories={tests.registered_repositories ?? []} onDirtyChange={setPlatformDirty}
        onSave={(platforms, platforms_version) => saveAutoTest({ platforms, platforms_version })} />
    </div>}
  </>;
}
