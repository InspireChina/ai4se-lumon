import { JqlPreview } from "./JqlPreview";
import { ChevronDown, LoaderCircle, Save, Stethoscope, Workflow } from "lucide-react";
import { useEffect, useState } from "react";
import { ApiError, dashboardApi } from "../../app/api";
import { IconTile } from "../../shared/DashboardIcon";
import { useI18n } from "../../shared/i18n";
import { describeSchedule } from "../../shared/schedule";
import type { AutoTestPreflight, AutoTestSettings, JiraColumn } from "../../shared/types";
import type { JiraColumns } from "./jiraColumns";
import { AutoTestWorkflowDialog } from "../autoTest/AutoTestWorkflowDialog";
import { messages } from "../autoTest/autoTestLabels";
import "../autoTest/autoTest.css";
import { platformLabels } from "./platformLabels";

const statusLabels = {
  qa_status: "settings.autoTestQaStatus",
  blocked_status: "settings.autoTestBlockedStatus",
  done_status: "settings.autoTestDoneStatus",
} as const;
type TestControls = Required<Pick<AutoTestSettings,
  "enabled" | "schedule_expression" | "trigger_jql" | keyof typeof statusLabels>>;

function resolveColumn(columns: JiraColumn[] | null | undefined, saved: string): string {
  const normalized = saved.trim().replace(/\s+/g, " ").toLowerCase();
  return columns?.find(column => [column.status, ...column.aliases].some(
    name => name.toLowerCase() === normalized,
  ))?.status ?? "";
}

export function AutoTestSettingsPanel({ workspaceId, board, settings, onDirtyChange, onSave }: {
  workspaceId: string;
  board: JiraColumns;
  settings?: AutoTestSettings;
  onDirtyChange: (dirty: boolean) => void;
  onSave: (update: Partial<AutoTestSettings>) => Promise<boolean>;
}): React.JSX.Element {
  const { t, locale } = useI18n();
  const labels = platformLabels[locale];
  const { enabled = false, schedule_expression = "", trigger_jql = "", qa_status = "", blocked_status = "", done_status = "Done" } = settings ?? {};
  const [draft, setDraft] = useState<TestControls>({ enabled, schedule_expression, trigger_jql, qa_status, blocked_status, done_status });
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string>();
  const controlsDirty = draft.enabled !== enabled || draft.schedule_expression !== schedule_expression
    || draft.trigger_jql !== trigger_jql || draft.qa_status !== qa_status || draft.blocked_status !== blocked_status || draft.done_status !== done_status;
  const scheduleHint = describeSchedule(draft.schedule_expression, t);
  const { configured, columns, retry } = board;
  const fields = Object.keys(statusLabels) as (keyof typeof statusLabels)[];
  const selectedStatuses = fields.map(field => resolveColumn(columns, draft[field]));
  const missing = selectedStatuses.includes("");
  const duplicate = !missing && new Set(selectedStatuses).size !== fields.length;
  const needsColumns = draft.qa_status !== qa_status || draft.blocked_status !== blocked_status || draft.done_status !== done_status
    || (draft.enabled && !enabled);
  const canSave = !saving && controlsDirty && (!draft.enabled || (configured && !!draft.trigger_jql.trim()))
    && (!needsColumns || (!missing && !duplicate));
  const loading = configured && columns === undefined;
  let columnNotice = "";
  if (columns === null) columnNotice = labels.columnsFailed;
  else if (columns?.length === 0) columnNotice = labels.noColumns;
  else if (columns && missing) columnNotice = labels.missingColumn;
  else if (duplicate) columnNotice = labels.distinctColumns;

  useEffect(() => {
    setDraft({ enabled, schedule_expression, trigger_jql, qa_status, blocked_status, done_status });
  }, [enabled, schedule_expression, trigger_jql, qa_status, blocked_status, done_status]);

  useEffect(() => { onDirtyChange(controlsDirty); }, [controlsDirty, onDirtyChange]);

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
          <IconTile name="auto-test" />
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
              {fields.map((field, index) => {
                const selected = selectedStatuses[index];
                const saved = draft[field];
                let placeholder = saved || labels.chooseColumn;
                if (!configured) placeholder = board.twgBlocked ? "—" : labels.connectJira;
                else if (loading) placeholder = labels.loadingColumns;
                return <label key={field}>
                  <span className="field-label">{t(statusLabels[field])}</span>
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
              <div className="at-jql">
                <label className="field-label" htmlFor="auto-test-jql">{t("settings.jiraQuery")}</label>
                <textarea id="auto-test-jql" className="text-input text-area mono" rows={2} maxLength={8000}
                  placeholder={t("settings.autoTestJqlPlaceholder")} spellCheck={false} value={draft.trigger_jql}
                  onChange={(event) => edit("trigger_jql", event.target.value)} />
                {draft.enabled && !draft.trigger_jql.trim() &&
                  <span className="field-help">{t("settings.autoTestJqlPlaceholder")}</span>}
                <TestTools key={workspaceId} workspaceId={workspaceId} source={board.source} jql={draft.trigger_jql} />
              </div>
            </fieldset>
            {controlsDirty && <div className="settings-actions">
              {saveError ? <span className="at-save-error" role="alert">{saveError}</span>
                : <span className="unsaved-label">{t("settings.unsaved")}</span>}
              <button type="button" className="button button-secondary" disabled={saving}
                onClick={() => setDraft({ enabled, schedule_expression, trigger_jql, qa_status, blocked_status, done_status })}>
                {labels.revert}
              </button>
              <button type="submit" className="button button-primary" disabled={!canSave}>
                {saving ? <LoaderCircle size={15} className="spin" aria-hidden="true" /> : <Save size={15} aria-hidden="true" />}
                {labels.saveTriggers}
              </button>
            </div>}
          </form>
        </div>
      ) : (
        <div className="loading-inline"><LoaderCircle className="spin" size={17} aria-hidden="true" />
          {t("app.readingWorkspace")}
        </div>
      )}
    </section>
  );
}

function TestTools({ workspaceId, source, jql }: {
  workspaceId: string;
  source: JiraColumns["source"];
  jql: string;
}): React.JSX.Element {
  const { locale, t } = useI18n();
  const copy = messages[locale];
  const [workflowOpen, setWorkflowOpen] = useState(false);
  const [checking, setChecking] = useState(false);
  const [preflight, setPreflight] = useState<AutoTestPreflight>();
  const [failed, setFailed] = useState(false);
  async function check(): Promise<void> {
    setChecking(true);
    setFailed(false);
    setPreflight(undefined);
    try {
      setPreflight(await dashboardApi.autoTestPreflight(workspaceId));
    } catch {
      setFailed(true);
    } finally {
      setChecking(false);
    }
  }
  const checkLabel = checking ? copy.checkingEnvironment : copy.checkEnvironment;
  return <div className="auto-test-tools">
    <JqlPreview workspaceId={workspaceId} source={source} jql={jql} actions={<>
      <button className="button button-secondary" type="button" disabled={checking} onClick={() => void check()}
        aria-label={checkLabel} title={checkLabel}>
        {checking ? <LoaderCircle className="spin" size={14} aria-hidden /> : <Stethoscope size={14} aria-hidden />}
        <span>{checkLabel}</span>
      </button>
      <button className="button button-secondary" type="button" aria-haspopup="dialog" onClick={() => setWorkflowOpen(true)}
        aria-label={copy.workflow} title={copy.workflow}>
        <Workflow size={14} aria-hidden /><span>{copy.workflow}</span>
      </button>
    </>} />
    {failed && <p role="alert">{t("app.dashboardRequestFailed")}</p>}
    {preflight && <ul className="auto-test-checks" aria-live="polite">
      {preflight.checks.map(check => <li key={check.name}>
        <strong>{check.name}</strong><p>{check.detail}</p>
        <span className={`status-pill status-${check.status === "ready" ? "ready" : check.status === "blocked" ? "warning" : "neutral"}`}>
          {copy[check.status]}
        </span>
      </li>)}
      {Object.entries(preflight.qa_variables).map(([name, present]) => <li key={name}>
        <code>{name}</code><span className="status-pill">{present ? copy.ready : copy.missing}</span>
      </li>)}
    </ul>}
    {workflowOpen && <AutoTestWorkflowDialog workspaceId={workspaceId} onClose={() => setWorkflowOpen(false)} />}
  </div>;
}
