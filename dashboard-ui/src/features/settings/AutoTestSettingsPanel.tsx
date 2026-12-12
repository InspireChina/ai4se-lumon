import { FlaskConical, LoaderCircle, Save } from "lucide-react";
import { useEffect, useState } from "react";
import { ApiError } from "../../app/api";
import { useI18n } from "../../shared/i18n";
import { describeSchedule } from "../../shared/schedule";
import type { AutoTestSettings } from "../../shared/types";
import { AutoTestPlatforms } from "./AutoTestPlatforms";
import { platformLabels } from "./platformLabels";

type TestControls = Pick<AutoTestSettings,
  "enabled" | "schedule_expression" | "trigger_jql" | "qa_status" | "blocked_status">;

export function AutoTestSettingsPanel({ settings, onDirtyChange, onSave }: {
  settings?: AutoTestSettings;
  onDirtyChange: (dirty: boolean) => void;
  onSave: (update: Partial<AutoTestSettings>) => Promise<boolean>;
}): React.JSX.Element {
  const { t, locale } = useI18n();
  const labels = platformLabels[locale];
  const { enabled = false, schedule_expression = "", trigger_jql = "", qa_status = "", blocked_status = "" } = settings ?? {};
  const [draft, setDraft] = useState<TestControls>({ enabled, schedule_expression, trigger_jql, qa_status, blocked_status });
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string>();
  const [platformDirty, setPlatformDirty] = useState(false);
  const controlsDirty = draft.enabled !== enabled || draft.schedule_expression !== schedule_expression
    || draft.trigger_jql !== trigger_jql || draft.qa_status !== qa_status || draft.blocked_status !== blocked_status;
  const dirty = controlsDirty || platformDirty;
  const scheduleHint = describeSchedule(draft.schedule_expression, t);

  useEffect(() => {
    setDraft({ enabled, schedule_expression, trigger_jql, qa_status, blocked_status });
  }, [enabled, schedule_expression, trigger_jql, qa_status, blocked_status]);

  useEffect(() => { onDirtyChange(dirty); }, [dirty, onDirtyChange]);

  function edit<Key extends keyof TestControls>(key: Key, value: TestControls[Key]): void {
    setSaveError(undefined);
    setDraft((previous) => ({ ...previous, [key]: value }));
  }

  async function save(): Promise<void> {
    if (!settings || saving || !controlsDirty) return;
    setSaving(true);
    setSaveError(undefined);
    try {
      await onSave(draft);
    } catch (reason) {
      setSaveError(reason instanceof ApiError ? reason.message : t("app.dashboardRequestFailed"));
    } finally {
      setSaving(false);
    }
  }

  return (
    <section id="auto-test-settings" className="panel settings-panel auto-test-settings-panel"
      aria-labelledby="auto-test-settings-title" tabIndex={-1}>
      <div className="panel-heading">
        <div className="settings-title">
          <span className="workspace-glyph glyph-amber"><FlaskConical size={18} aria-hidden="true" /></span>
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
        <div className="auto-test-settings-content">
          <form id="auto-test-schedule-form" onSubmit={(event) => { event.preventDefault(); void save(); }}>
            <fieldset className="auto-test-settings-fields" disabled={saving}>
              <label className="at-schedule">
                <span className="at-field-heading">
                  <span className="field-label" id="auto-test-schedule-label">{t("settings.autoTestSchedule")}</span>
                  {scheduleHint && <span id="auto-test-schedule-hint" className="at-schedule-hint">{scheduleHint}</span>}
                </span>
                <input name="schedule_expression" className="text-input mono" value={draft.schedule_expression}
                  aria-labelledby="auto-test-schedule-label" aria-describedby={scheduleHint ? "auto-test-schedule-hint" : undefined}
                  onChange={(event) => edit("schedule_expression", event.target.value)} />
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
              <label className="at-jql">
                <span className="field-label">{t("settings.jiraQuery")}</span>
                <textarea id="auto-test-jql" className="text-input text-area mono" rows={2} maxLength={8000}
                  placeholder={t("settings.autoTestJqlPlaceholder")} spellCheck={false} value={draft.trigger_jql}
                  onChange={(event) => edit("trigger_jql", event.target.value)} />
              </label>
            </fieldset>
            {controlsDirty && <div className="settings-actions">
              {saveError ? <span className="at-save-error" role="alert">{saveError}</span>
                : <span className="unsaved-label">{t("settings.unsaved")}</span>}
              <button type="button" className="button button-secondary" disabled={saving}
                onClick={() => setDraft({ enabled, schedule_expression, trigger_jql, qa_status, blocked_status })}>
                {labels.revert}
              </button>
              <button type="submit" className="button button-primary" disabled={saving}>
                {saving ? <LoaderCircle size={15} className="spin" aria-hidden="true" /> : <Save size={15} aria-hidden="true" />}
                {labels.saveTriggers}
              </button>
            </div>}
          </form>
          <AutoTestPlatforms profiles={settings.platforms ?? []} version={settings.platforms_version}
            repositories={settings.registered_repositories ?? []} onDirtyChange={setPlatformDirty}
            onSave={(platforms, platforms_version) => onSave({ platforms, platforms_version })} />
        </div>
      ) : (
        <div className="loading-inline"><LoaderCircle className="spin" size={17} aria-hidden="true" />
          {t("app.readingWorkspace")}
        </div>
      )}
    </section>
  );
}
