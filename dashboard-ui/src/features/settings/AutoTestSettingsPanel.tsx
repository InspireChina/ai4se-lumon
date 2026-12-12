import { ChevronDown, FlaskConical, LoaderCircle, Save } from "lucide-react";
import { useEffect, useState } from "react";
import { ApiError, dashboardApi } from "../../app/api";
import { useI18n } from "../../shared/i18n";
import { describeSchedule } from "../../shared/schedule";
import type { AutoTestSettings, JiraColumn, JiraSettings } from "../../shared/types";
import { AutoTestPlatforms } from "./AutoTestPlatforms";
import { platformLabels } from "./platformLabels";

type TestControls = Pick<AutoTestSettings,
  "enabled" | "schedule_expression" | "trigger_jql" | "qa_status" | "blocked_status">;

function useJiraColumns(workspaceId: string, site: string, project: string) {
  const [revision, reload] = useState(0);
  const [lookup, setLookup] = useState<{ scope: string; columns: JiraColumn[] | null }>();
  const scope = site && project ? `${workspaceId}/${site}/${project}/${revision}` : "";
  useEffect(() => {
    if (!scope) return;
    const controller = new AbortController();
    const { signal } = controller;
    void dashboardApi.autoTestJiraColumns(workspaceId, signal).then(columns => {
      if (!signal.aborted) setLookup({ scope, columns });
    }).catch(() => {
      if (!signal.aborted) setLookup({ scope, columns: null });
    });
    return () => controller.abort();
  }, [scope, workspaceId]);
  return {
    configured: Boolean(scope),
    columns: lookup?.scope === scope ? lookup.columns : undefined,
    retry: () => reload(value => value + 1),
  };
}

function resolveColumn(columns: JiraColumn[] | null | undefined, saved: string): string {
  const normalized = saved.trim().replace(/\s+/g, " ").toLowerCase();
  return columns?.find(column => [column.status, ...column.aliases].some(
    name => name.toLowerCase() === normalized,
  ))?.status ?? "";
}

export function AutoTestSettingsPanel({ workspaceId, jira, settings, onDirtyChange, onSave }: {
  workspaceId: string;
  jira?: JiraSettings;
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
  const { configured, columns, retry } = useJiraColumns(
    workspaceId, jira?.site ?? settings?.jira_site ?? "", jira?.project ?? settings?.jira_project ?? "",
  );
  const qa = resolveColumn(columns, draft.qa_status);
  const blocked = resolveColumn(columns, draft.blocked_status);
  const needsColumns = draft.qa_status !== qa_status || draft.blocked_status !== blocked_status
    || (draft.enabled && !enabled);
  const canSave = !saving && controlsDirty && (!needsColumns || Boolean(qa && blocked && qa !== blocked));
  const loading = configured && columns === undefined;
  const duplicate = Boolean(qa && qa === blocked);
  let columnNotice = "";
  if (columns === null) columnNotice = labels.columnsFailed;
  else if (columns?.length === 0) columnNotice = labels.noColumns;
  else if (columns && (!qa || !blocked)) columnNotice = labels.missingColumn;
  else if (duplicate) columnNotice = labels.distinctColumns;

  useEffect(() => {
    setDraft({ enabled, schedule_expression, trigger_jql, qa_status, blocked_status });
  }, [enabled, schedule_expression, trigger_jql, qa_status, blocked_status]);

  useEffect(() => { onDirtyChange(dirty); }, [dirty, onDirtyChange]);

  function edit<Key extends keyof TestControls>(key: Key, value: TestControls[Key]): void {
    setSaveError(undefined);
    setDraft((previous) => ({ ...previous, [key]: value }));
  }

  async function save(): Promise<void> {
    if (!settings || !canSave) return;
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
              {(["qa_status", "blocked_status"] as const).map(field => {
                const isQa = field === "qa_status";
                const selected = isQa ? qa : blocked;
                const saved = draft[field];
                let placeholder = saved || labels.chooseColumn;
                if (!configured) placeholder = labels.connectJira;
                else if (loading) placeholder = labels.loadingColumns;
                return <label key={field}>
                  <span className="field-label">{t(isQa ? "settings.autoTestQaStatus" : "settings.autoTestBlockedStatus")}</span>
                  <span className="at-jira-column">
                    <select name={field} className="text-input" value={selected} disabled={!columns?.length}
                      aria-busy={loading} aria-describedby={columnNotice ? "at-jira-notice" : undefined}
                      onChange={event => edit(field, event.target.value)}>
                      {!selected && <option value="" disabled>{placeholder}</option>}
                      {columns?.map(column => <option key={column.status} value={column.status}>
                        {column.label}
                      </option>)}
                    </select>
                    <ChevronDown size={15} aria-hidden="true" />
                  </span>
                </label>;
              })}
              {columnNotice && <div className="at-jira-notice">
                <span id="at-jira-notice" role="status">{columnNotice}</span>
                {!duplicate && <button type="button" className="button button-secondary" onClick={retry}>{labels.retryColumns}</button>}
              </div>}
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
              <button type="submit" className="button button-primary" disabled={!canSave}>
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
