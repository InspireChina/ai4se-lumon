import { FlaskConical, LoaderCircle, Save } from "lucide-react";
import { useEffect, useState } from "react";
import { useI18n } from "../../shared/i18n";
import { describeSchedule } from "../../shared/schedule";
import type { AutoTestSettings } from "../../shared/types";
import { AutoTestPlatforms } from "./AutoTestPlatforms";
import { platformLabels } from "./platformLabels";

type TestControls = Pick<AutoTestSettings,
  "enabled" | "schedule_expression" | "trigger_jql" | "qa_status" | "blocked_status">;

export function AutoTestSettingsPanel({ settings, mcpServers, mcpListFailed, onDirtyChange, onSave }: {
  settings?: AutoTestSettings;
  mcpServers?: string[];
  mcpListFailed?: boolean;
  onDirtyChange: (dirty: boolean) => void;
  onSave: (update: Partial<AutoTestSettings>) => Promise<boolean>;
}): React.JSX.Element {
  const { t, locale } = useI18n();
  const labels = platformLabels[locale];
  const { enabled = false, schedule_expression = "", trigger_jql = "", qa_status = "", blocked_status = "" } = settings ?? {};
  const [draft, setDraft] = useState<TestControls>({ enabled, schedule_expression, trigger_jql, qa_status, blocked_status });
  const [saving, setSaving] = useState(false);
  const [platformDirty, setPlatformDirty] = useState(false);
  const [capabilityDraft, setCapabilityDraft] = useState<boolean>();
  const [approvalsDraft, setApprovalsDraft] = useState<string[]>();
  const savedCapabilities = settings?.use_capabilities ?? true;
  const savedApprovals = settings?.allowed_mcp_servers ?? [];
  const useCapabilities = capabilityDraft ?? savedCapabilities;
  const approvedServers = approvalsDraft ?? savedApprovals;
  const serverNames = Array.from(new Set([...(mcpServers ?? []), ...savedApprovals, ...approvedServers]));
  const approvalsDirty = approvedServers.length !== savedApprovals.length
    || approvedServers.some(name => !savedApprovals.includes(name));
  const controlsDirty = draft.enabled !== enabled || draft.schedule_expression !== schedule_expression
    || useCapabilities !== savedCapabilities || approvalsDirty
    || draft.trigger_jql !== trigger_jql || draft.qa_status !== qa_status || draft.blocked_status !== blocked_status;
  const dirty = controlsDirty || platformDirty;
  const scheduleHint = describeSchedule(draft.schedule_expression, t);

  useEffect(() => {
    setDraft({ enabled, schedule_expression, trigger_jql, qa_status, blocked_status });
  }, [enabled, schedule_expression, trigger_jql, qa_status, blocked_status]);

  useEffect(() => { onDirtyChange(dirty); }, [dirty, onDirtyChange]);

  function edit<Key extends keyof TestControls>(key: Key, value: TestControls[Key]): void {
    setDraft((previous) => ({ ...previous, [key]: value }));
  }

  async function save(): Promise<void> {
    if (!settings || saving || !controlsDirty) return;
    setSaving(true);
    try {
      if (await onSave({
        ...draft,
        ...(useCapabilities !== savedCapabilities ? { use_capabilities: useCapabilities } : {}),
        ...(approvalsDirty ? { allowed_mcp_servers: approvedServers } : {}),
      })) {
        setCapabilityDraft(undefined);
        setApprovalsDraft(undefined);
      }
    } finally {
      setSaving(false);
    }
  }

  return (
    <section id="auto-test-settings" className="panel settings-panel auto-test-settings-panel"
      aria-labelledby="auto-test-settings-title" tabIndex={-1}>
      <div className="panel-heading">
        <div className="settings-title">
          <span className="workspace-glyph at-glyph-accent"><FlaskConical size={21} aria-hidden="true" /></span>
          <h2 id="auto-test-settings-title">{t("app.autoTest")}</h2>
        </div>
        {settings && (
          <div className="settings-heading-actions">
            <label className={`settings-toggle ${draft.enabled ? "is-enabled" : ""}`}>
              <span>{draft.enabled ? t("settings.enabled") : t("settings.disabled")}</span>
              <input type="checkbox" role="switch" checked={draft.enabled} disabled={saving}
                aria-label={t("settings.autoTestToggleAria")}
                onChange={(event) => edit("enabled", event.target.checked)} />
              <span className="settings-switch" aria-hidden="true"><span className="settings-switch-thumb" /></span>
            </label>
          </div>
        )}
      </div>
      {settings ? (
        <>
          <div className="auto-test-settings-content">
            <form id="auto-test-schedule-form" onSubmit={(event) => { event.preventDefault(); void save(); }}>
              <fieldset className="auto-test-settings-fields" disabled={saving}>
                <label>
                  <span className="field-label" id="auto-test-schedule-label">{t("settings.autoTestSchedule")}</span>
                  <input name="schedule_expression" className="text-input mono" value={draft.schedule_expression}
                    aria-labelledby="auto-test-schedule-label" aria-describedby={scheduleHint ? "auto-test-schedule-hint" : undefined}
                    onChange={(event) => edit("schedule_expression", event.target.value)} />
                  {scheduleHint && <span id="auto-test-schedule-hint" className="at-schedule-hint">{scheduleHint}</span>}
                </label>
                <label>
                  <span className="field-label">{t("settings.jiraQuery")}</span>
                  <textarea id="auto-test-jql" className="text-input text-area mono" rows={2} maxLength={8000}
                    placeholder={t("settings.autoTestJqlPlaceholder")} spellCheck={false} value={draft.trigger_jql}
                    onChange={(event) => edit("trigger_jql", event.target.value)} />
                </label>
                <label>
                  <span className="field-label">{t("settings.autoTestQaStatus")}</span>
                  <input name="qa_status" className="text-input" value={draft.qa_status} required maxLength={100}
                    onChange={(event) => edit("qa_status", event.target.value)} />
                </label>
                <label>
                  <span className="field-label">{t("settings.autoTestBlockedStatus")}</span>
                  <input name="blocked_status" className="text-input" value={draft.blocked_status} required maxLength={100}
                    onChange={(event) => edit("blocked_status", event.target.value)} />
                </label>
              </fieldset>
            </form>
            <AutoTestPlatforms profiles={settings.platforms ?? []} version={settings.platforms_version}
              repositories={settings.registered_repositories ?? []} onDirtyChange={setPlatformDirty}
              onSave={(platforms, platforms_version) => onSave({ platforms, platforms_version })} />
            <fieldset className="at-capability-settings" disabled={saving} aria-describedby="at-mcp-hint">
              <legend>{labels.capabilitySettings}</legend>
              <label>
                <input type="checkbox" role="switch" checked={useCapabilities}
                  onChange={event => setCapabilityDraft(event.target.checked)} />
                {labels.useCapabilities}
              </label>
              <p id="at-mcp-hint" className="at-field-hint">{labels.mcpHint}</p>
              {serverNames.map(name => {
                const approved = approvedServers.includes(name);
                return <label key={name}>
                  <input type="checkbox" checked={approved}
                    disabled={!approved && (!useCapabilities || !mcpServers?.includes(name))}
                    onChange={event => setApprovalsDraft(event.target.checked
                      ? [...approvedServers, name]
                      : approvedServers.filter(server => server !== name))} />
                  <span>{name}</span>
                </label>;
              })}
              {mcpListFailed && <p role="status" className="at-field-hint">{labels.mcpUnavailable}</p>}
              {!mcpListFailed && serverNames.length === 0 &&
                <p className="at-field-hint">{mcpServers ? labels.noMcp : labels.mcpLoading}</p>}
            </fieldset>
          </div>
          <div className="settings-actions">
            {controlsDirty && <span className="unsaved-label">{t("settings.unsaved")}</span>}
            <button type="submit" form="auto-test-schedule-form" className="button button-primary"
              disabled={saving || !controlsDirty} aria-label={t("settings.autoTestSaveAria")}>
              {saving ? <LoaderCircle size={16} className="spin" aria-hidden="true" /> : <Save size={16} aria-hidden="true" />}
              {t("settings.webhookSave")}
            </button>
          </div>
        </>
      ) : (
        <div className="loading-inline"><LoaderCircle className="spin" size={17} aria-hidden="true" />
          {t("app.readingWorkspace")}
        </div>
      )}
    </section>
  );
}
