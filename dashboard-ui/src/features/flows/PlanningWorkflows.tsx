import { LoaderCircle } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { dashboardApi } from "../../app/api";
import { useI18n } from "../../shared/i18n";
import type { PlanningWorkflow } from "../../shared/types";
import { MarkdownPreview } from "./MarkdownPreview";

const plans = {
  "lumon-story-planning": { name: "Story Planning", example: "flows.storyExample" },
  "lumon-technical-planning": { name: "Technical Planning", example: "flows.technicalExample" },
} as const;

export function usePlanningWorkflows(
  workspaceId: string,
  onNotice: (message: string) => void,
  onError: (message: string) => void,
) {
  const { t } = useI18n();
  const [entries, setEntries] = useState<PlanningWorkflow[]>([]);
  const [revision, setRevision] = useState(0);
  const [loading, setLoading] = useState(true);
  const [failed, setFailed] = useState(false);
  const [saving, setSaving] = useState<string | null>(null);
  const request = useRef(0);

  useEffect(() => {
    const current = ++request.current;
    setLoading(true);
    setFailed(false);
    void dashboardApi.listPlanningWorkflows(workspaceId).then((items) => {
      if (current === request.current) setEntries(items.filter((item) => Object.hasOwn(plans, item.flow_id)));
    }).catch(() => {
      if (current === request.current) { setEntries([]); setFailed(true); }
    }).finally(() => {
      if (current === request.current) setLoading(false);
    });
    return () => { request.current++; };
  }, [workspaceId, revision]);

  async function toggle(entry: PlanningWorkflow): Promise<void> {
    if (saving || loading || !entry.codex_enabled) return;
    const current = request.current;
    setSaving(entry.skill_id);
    try {
      await dashboardApi.setSkillEnabled(workspaceId, entry.skill_id, !entry.enabled);
      if (current !== request.current) return;
      setEntries((items) => items.map((item) =>
        item.skill_id === entry.skill_id ? { ...item, enabled: !entry.enabled } : item
      ));
      onNotice(t("flows.saved"));
    } catch {
      if (current === request.current) onError(t("skills.saveFailed"));
    } finally {
      setSaving(null);
    }
  }

  const items = entries.map((entry) => {
    const plan = plans[entry.flow_id];
    return {
      flow_id: entry.flow_id, name: plan.name, enabled: entry.enabled,
      brief: t("flows.feishuAgent"), path: entry.flow_id, valid: true, error: null,
      preview: (
        <PlanningPreview key={entry.flow_id} entry={entry} name={plan.name} example={t(plan.example)}
          busy={loading || saving !== null} saving={saving === entry.skill_id}
          onToggle={() => void toggle(entry)} />
      ),
    };
  });
  return {
    items, loading: loading || saving !== null,
    error: failed ? t("flows.planningFailed") : "",
    refresh: () => setRevision((value) => value + 1),
  };
}

function PlanningPreview({ entry, name, example, busy, saving, onToggle }: {
  entry: PlanningWorkflow;
  name: string;
  example: string;
  busy: boolean;
  saving: boolean;
  onToggle: () => void;
}): React.JSX.Element {
  const { t } = useI18n();
  const [instructions, setInstructions] = useState(false);
  return <>
    <div className="flow-editor-heading">
      <div>
        <h2>{name}</h2>
        <div className="mono flow-editor-path">{entry.flow_id}</div>
      </div>
      <label className={`settings-toggle ${entry.enabled ? "is-enabled" : ""}`}>
        {saving && <LoaderCircle size={14} className="spin" />}
        <span>{t(entry.enabled ? "flows.enabled" : "flows.disabled")}</span>
        <input role="switch" type="checkbox" aria-label={name} checked={entry.enabled}
          disabled={busy || !entry.codex_enabled} onChange={onToggle} />
        <span className="settings-switch" aria-hidden="true"><span className="settings-switch-thumb" /></span>
      </label>
    </div>
    {!entry.codex_enabled && <p className="flow-editor-error">{t("skills.codexDisabled")}</p>}
    <div className="flow-view-toggle" role="group" aria-label={t("flows.viewMode")}>
      <button type="button" aria-pressed={!instructions} onClick={() => setInstructions(false)}>{t("flows.feishuAgent")}</button>
      <button type="button" aria-pressed={instructions} onClick={() => setInstructions(true)}>{t("flows.instructions")}</button>
    </div>
    {instructions ? <MarkdownPreview content={entry.content ?? t("flows.noPreview")} metadataLabel={t("flows.metadata")} /> :
      <div className="flow-markdown-preview">
        <h3>{t("flows.startInFeishu")}</h3>
        <blockquote>{example}</blockquote>
        <p>{t("flows.planningReview")}</p>
        <p className="muted">{t("flows.sharedSwitch")}</p>
      </div>}
  </>;
}
