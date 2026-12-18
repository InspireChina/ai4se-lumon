import { LoaderCircle, Save } from "lucide-react";
import { useEffect, useState } from "react";
import { IconTile } from "../../shared/DashboardIcon";
import { useI18n } from "../../shared/i18n";
import type { SettingsUpdate, WorkspaceSettings } from "../../shared/types";
import { FieldLabelWithHelp, HelpTooltip } from "../shared/HelpTooltip";

export function AutoScanSettingsPanel({ settings, twgReady = true, onSave, onDirtyChange }: {
  twgReady?: boolean;
  settings: WorkspaceSettings;
  onSave: (update: SettingsUpdate) => Promise<boolean>;
  onDirtyChange: (dirty: boolean) => void;
}): React.JSX.Element {
  const { t } = useI18n();
  const saved = settings.auto_scan;
  const [enabled, setEnabled] = useState(saved.enabled);
  const [createJiraBugs, setCreateJiraBugs] = useState(saved.create_jira_bugs);
  const [lookbackDays, setLookbackDays] = useState(String(saved.lookback_days));
  const [scheduleExpression, setScheduleExpression] = useState(saved.schedule_expression);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    setEnabled(saved.enabled);
    setCreateJiraBugs(saved.create_jira_bugs);
    setLookbackDays(String(saved.lookback_days));
    setScheduleExpression(saved.schedule_expression);
  }, [settings.workspace_id, saved.enabled, saved.create_jira_bugs, saved.lookback_days, saved.schedule_expression]);

  const hasChanges = enabled !== saved.enabled
    || createJiraBugs !== saved.create_jira_bugs
    || lookbackDays !== String(saved.lookback_days)
    || scheduleExpression !== saved.schedule_expression;
  useEffect(() => { onDirtyChange(hasChanges); }, [hasChanges, onDirtyChange]);
  const jiraConfigured = settings.jira?.configured === true;
  const jiraReady = jiraConfigured && twgReady;
  const needsJira = createJiraBugs && (!jiraConfigured || (!twgReady && !saved.create_jira_bugs));

  async function save(): Promise<void> {
    setSaving(true);
    try {
      const success = await onSave({
        feishu_webhook: { enabled: settings.feishu_webhook.enabled },
        auto_scan: {
          enabled,
          create_jira_bugs: createJiraBugs,
          lookback_days: Number(lookbackDays),
          schedule_expression: scheduleExpression.trim(),
        },
      });
      if (success) onDirtyChange(false);
    } finally {
      setSaving(false);
    }
  }

  return <section className="panel settings-panel auto-scan-settings-panel">
    <div className="panel-heading">
      <div className="settings-title">
        <IconTile name="auto-scan" />
        <div className="field-label-heading">
          <h2>{t("settings.autoScan")}</h2>
          <HelpTooltip helpId="auto-scan-overview-help" label={t("settings.autoScan")} help={t("settings.autoScanDescription")} />
        </div>
      </div>
      <div className="settings-heading-actions">
        {hasChanges && <span className="unsaved-label">{t("settings.unsaved")}</span>}
        <label className={`settings-toggle ${enabled ? "is-enabled" : ""}`}>
          <span>{enabled ? t("settings.enabled") : t("settings.disabled")}</span>
          <input type="checkbox" role="switch" checked={enabled} aria-label={t("settings.autoScanToggleAria")} onChange={(event) => setEnabled(event.target.checked)} />
          <span className="settings-switch" aria-hidden="true"><span className="settings-switch-thumb" /></span>
        </label>
      </div>
    </div>
    <div className="auto-scan-fields">
      <div className="form-grid">
        <div>
          <FieldLabelWithHelp htmlFor="auto-scan-lookback" helpId="auto-scan-lookback-help" label={t("settings.autoScanLookback")} help={t("settings.autoScanLookbackHelp")} />
          <input id="auto-scan-lookback" className="text-input" type="number" min="1" max="365" value={lookbackDays} aria-describedby="auto-scan-lookback-help" onChange={(event) => setLookbackDays(event.target.value)} />
        </div>
        <div>
          <FieldLabelWithHelp htmlFor="auto-scan-schedule" helpId="auto-scan-schedule-help" label={t("settings.autoScanSchedule")} help={t("settings.autoScanScheduleHelp")} />
          <input id="auto-scan-schedule" className="text-input mono" value={scheduleExpression} placeholder="0 12 * * 1-5" aria-describedby="auto-scan-schedule-help" onChange={(event) => setScheduleExpression(event.target.value)} />
        </div>
        <div className="field-full">
          <label className={`settings-toggle ${createJiraBugs ? "is-enabled" : ""}`}>
            <span>{t("settings.autoScanCreateJiraBugs")}</span>
            <input id="auto-scan-create-jira-bugs" type="checkbox" role="switch" checked={createJiraBugs} disabled={!jiraReady && !createJiraBugs}
              aria-describedby={jiraConfigured ? undefined : "auto-scan-jira-setup"} onChange={(event) => setCreateJiraBugs(event.target.checked)} />
            <span className="settings-switch" aria-hidden="true"><span className="settings-switch-thumb" /></span>
          </label>
          {!jiraConfigured && <p id="auto-scan-jira-setup" className="sr-only">{t("settings.autoScanJiraSetup")}</p>}
        </div>
      </div>
    </div>
    <div className="settings-actions">
      <button className="button button-primary" type="button" onClick={() => void save()} disabled={saving || !hasChanges || needsJira} aria-label={`${t("settings.webhookSave")} ${t("settings.autoScan")}`}>
        {saving ? <LoaderCircle size={16} className="spin" /> : <Save size={16} />}{t("settings.webhookSave")}
      </button>
    </div>
  </section>;
}
