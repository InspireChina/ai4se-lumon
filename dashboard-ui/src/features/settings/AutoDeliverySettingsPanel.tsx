import { LoaderCircle, Save } from "lucide-react";
import { useEffect, useState } from "react";
import { FieldLabelWithHelp, HelpTooltip } from "../shared/HelpTooltip";
import { IconTile } from "../../shared/DashboardIcon";
import { useI18n } from "../../shared/i18n";
import type { DeliveryPublishMode, SettingsUpdate, WorkspaceSettings } from "../../shared/types";

interface AutoDeliverySettingsPanelProps {
  settings: WorkspaceSettings;
  onSave: (update: SettingsUpdate) => Promise<boolean>;
  onDirtyChange: (dirty: boolean) => void;
}

export function AutoDeliverySettingsPanel({
  settings,
  onSave,
  onDirtyChange,
}: AutoDeliverySettingsPanelProps): React.JSX.Element {
  const { t } = useI18n();
  const savedHooks = settings.auto_delivery.trigger_hooks.join("\n");
  const savedNotifications = settings.auto_delivery.feishu_notifications ?? true;
  const webhookReady = settings.feishu_webhook.enabled && settings.feishu_webhook.configured;
  const [enabled, setEnabled] = useState(settings.auto_delivery.enabled);
  const [notifications, setNotifications] = useState(savedNotifications);
  const [triggerHooks, setTriggerHooks] = useState(savedHooks);
  const [scheduleExpression, setScheduleExpression] = useState(
    settings.auto_delivery.schedule_expression,
  );
  const [triggerJql, setTriggerJql] = useState(settings.auto_delivery.trigger_jql);
  const [publishMode, setPublishMode] = useState(settings.auto_delivery.publish_mode);
  const [targetBranch, setTargetBranch] = useState(settings.auto_delivery.target_branch);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    setEnabled(settings.auto_delivery.enabled);
    setNotifications(savedNotifications);
    setTriggerHooks(savedHooks);
    setScheduleExpression(settings.auto_delivery.schedule_expression);
    setTriggerJql(settings.auto_delivery.trigger_jql);
    setPublishMode(settings.auto_delivery.publish_mode);
    setTargetBranch(settings.auto_delivery.target_branch);
  }, [
    settings.workspace_id,
    settings.auto_delivery.enabled,
    savedNotifications,
    savedHooks,
    settings.auto_delivery.schedule_expression,
    settings.auto_delivery.trigger_jql,
    settings.auto_delivery.publish_mode,
    settings.auto_delivery.target_branch,
  ]);

  const controlsChanged = enabled !== settings.auto_delivery.enabled
    || triggerHooks !== savedHooks
    || scheduleExpression !== settings.auto_delivery.schedule_expression
    || triggerJql !== settings.auto_delivery.trigger_jql
    || publishMode !== settings.auto_delivery.publish_mode
    || targetBranch !== settings.auto_delivery.target_branch;
  const hasChanges = controlsChanged || notifications !== savedNotifications;
  const missingTrigger = enabled && (
    !settings.auto_delivery.jira_site.trim() || !triggerJql.trim() || !triggerHooks.trim()
  );

  useEffect(() => { onDirtyChange(hasChanges); }, [hasChanges, onDirtyChange]);

  async function save(): Promise<void> {
    setSaving(true);
    try {
      const update: NonNullable<SettingsUpdate["auto_delivery"]> = controlsChanged ? {
        enabled,
        trigger_hooks: triggerHooks.trim() ? [triggerHooks.trim()] : [],
        schedule_expression: scheduleExpression.trim(),
        trigger_jql: triggerJql.trim(),
        publish_mode: publishMode,
        target_branch: targetBranch.trim(),
      } : {};
      if (notifications !== savedNotifications) update.feishu_notifications = notifications;
      const saved = await onSave({ auto_delivery: update });
      if (saved) onDirtyChange(false);
    } finally {
      setSaving(false);
    }
  }

  return (
    <section className="panel settings-panel auto-delivery-settings-panel">
      <div className="panel-heading">
        <div className="settings-title">
          <IconTile name="auto-delivery" />
          <h2>{t("settings.autoDelivery")}</h2>
        </div>
        <div className="settings-heading-actions">
          {hasChanges && <span className="unsaved-label">{t("settings.unsaved")}</span>}
          <label className={`settings-toggle ${enabled ? "is-enabled" : ""}`}>
            <span>{enabled ? t("settings.enabled") : t("settings.disabled")}</span>
            <input
              type="checkbox"
              role="switch"
              checked={enabled}
              aria-label={t("settings.autoDeliveryToggleAria")}
              onChange={(event) => setEnabled(event.target.checked)}
            />
            <span className="settings-switch" aria-hidden="true"><span className="settings-switch-thumb" /></span>
          </label>
        </div>
      </div>
      <div className="auto-delivery-fields">
        <div className={publishMode === "local" ? "form-grid" : "form-grid with-branch"}>
          <div>
            <FieldLabelWithHelp htmlFor="auto-delivery-schedule" helpId="auto-delivery-schedule-help"
              label={t("settings.autoDeliverySchedule")} help={t("settings.autoDeliveryScheduleHelp")} />
            <input
              id="auto-delivery-schedule"
              className="text-input mono"
              value={scheduleExpression}
              placeholder="*/5 * * * *"
              aria-describedby="auto-delivery-schedule-help"
              onChange={(event) => setScheduleExpression(event.target.value)}
            />
          </div>
          <div>
            <FieldLabelWithHelp htmlFor="auto-delivery-publish-mode" helpId="auto-delivery-publish-help"
              label={t("settings.autoDeliveryPublishMode")} help={t("settings.autoDeliveryPublishHelp")} />
            <select
              id="auto-delivery-publish-mode"
              className="text-input"
              value={publishMode}
              aria-describedby="auto-delivery-publish-help"
              onChange={(event) => setPublishMode(event.target.value as DeliveryPublishMode)}
            >
              <option value="local">{t("settings.autoDeliveryPublishLocal")}</option>
              <option value="branch">{t("settings.autoDeliveryPublishBranch")}</option>
              <option value="pr">{t("settings.autoDeliveryPublishPr")}</option>
              <option value="direct">{t("settings.autoDeliveryPublishDirect")}</option>
            </select>
          </div>
          {publishMode !== "local" && <div>
            <FieldLabelWithHelp htmlFor="auto-delivery-target-branch" helpId="auto-delivery-target-help"
              label={t("settings.autoDeliveryTargetBranch")} help={t("settings.autoDeliveryTargetBranchHelp")} />
            <input
              id="auto-delivery-target-branch"
              className="text-input mono"
              value={targetBranch}
              maxLength={256}
              placeholder={t("settings.autoDeliveryTargetBranchPlaceholder")}
              aria-describedby="auto-delivery-target-help"
              autoCapitalize="none"
              autoCorrect="off"
              spellCheck={false}
              onChange={(event) => setTargetBranch(event.target.value)}
            />
          </div>}
          <div className="delivery-editor">
            <FieldLabelWithHelp htmlFor="auto-delivery-jql" helpId="auto-delivery-jql-help"
              label={t("settings.jiraQuery")} help={t("settings.autoDeliveryJqlHelp")} />
            <textarea id="auto-delivery-jql" className="text-input text-area mono" rows={8}
              maxLength={8000} spellCheck={false} value={triggerJql} aria-describedby="auto-delivery-jql-help"
              placeholder={'sprint in openSprints() AND status = "To Do" AND Flagged = Impediment ORDER BY Rank ASC'}
              onChange={(event) => setTriggerJql(event.target.value)} />
          </div>
          <div className="delivery-editor">
            <FieldLabelWithHelp htmlFor="auto-delivery-hooks" helpId="auto-delivery-hooks-help"
              label={t("settings.autoDeliveryHooks")} help={t("settings.autoDeliveryHooksHelp")} />
            <textarea
              id="auto-delivery-hooks"
              aria-describedby="auto-delivery-hooks-help"
              className="text-input text-area"
              rows={8}
              maxLength={8000}
              value={triggerHooks}
              placeholder={t("settings.autoDeliveryHooksPlaceholder")}
              onChange={(event) => setTriggerHooks(event.target.value)}
            />
          </div>
        </div>
      </div>
      {missingTrigger && <p className="settings-description" role="status">{t("settings.autoDeliveryMissingTrigger")}</p>}
      <div className="settings-actions delivery-actions">
        <div>
          <div className="field-label-heading">
            <label htmlFor="auto-delivery-feishu" className={`settings-toggle ${notifications ? "is-enabled" : ""}`}>
              <input id="auto-delivery-feishu" type="checkbox" role="switch" checked={notifications}
                disabled={saving} onChange={event => setNotifications(event.target.checked)}
                aria-describedby={notifications && !webhookReady
                  ? "auto-delivery-feishu-help auto-delivery-feishu-setup" : "auto-delivery-feishu-help"} />
              <span className="settings-switch" aria-hidden="true"><span className="settings-switch-thumb" /></span>
              <span>{t("settings.autoDeliveryFeishu")}</span>
            </label>
            <HelpTooltip helpId="auto-delivery-feishu-help" label={t("settings.autoDeliveryFeishu")}
              help={t("settings.autoDeliveryFeishuHelp")} />
          </div>
          {notifications && !webhookReady && <p id="auto-delivery-feishu-setup" className="field-help">
            {t("settings.autoDeliveryFeishuSetup")}
          </p>}
        </div>
        <button className="button button-primary" type="button" onClick={() => void save()}
          disabled={saving || !hasChanges || (controlsChanged && missingTrigger)}
          aria-label={`${t("settings.webhookSave")} ${t("settings.autoDelivery")}`}>
          {saving ? <LoaderCircle size={16} className="spin" /> : <Save size={16} />}{t("settings.webhookSave")}
        </button>
      </div>
    </section>
  );
}
