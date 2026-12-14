import { useEffect, useRef, useState } from "react";
import { dashboardApi } from "../../app/api";
import { useI18n } from "../../shared/i18n";
import type { FlowDocument, PlanningWorkflow } from "../../shared/types";

const plans = {
  "lumon-story-planning": "Story Planning",
  "lumon-technical-planning": "Technical Planning",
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
        item.skill_id === entry.skill_id ? { ...item, enabled: !entry.enabled, schedule_enabled: false } : item
      ));
      onNotice(t("flows.saved"));
    } catch {
      if (current === request.current) onError(t("skills.saveFailed"));
    } finally {
      setSaving(null);
    }
  }

  function scheduleSaved(saved: FlowDocument) {
    setEntries((items) => items.map((item) => item.flow_id === saved.flow_id
      ? { ...item, schedule_enabled: saved.schedule_enabled, schedule_expression: saved.schedule_expression }
      : item
    ));
  }

  const items = entries.map((entry) => {
    const name = plans[entry.flow_id];
    return {
      flow_id: entry.flow_id, name, enabled: entry.enabled,
      brief: t(entry.flow_id === "lumon-story-planning" ? "flows.storyBrief" : "flows.technicalBrief"),
      path: entry.flow_id, valid: true, error: null,
      content: entry.content ?? "",
      schedule_enabled: entry.schedule_enabled,
      schedule_expression: entry.schedule_expression,
      unavailable: entry.content === null ? t("flows.noPreview") : null,
      toggle: () => toggle(entry),
      toggleTitle: t("flows.sharedSwitch"),
      toggleDisabled: loading || saving !== null || !entry.codex_enabled,
      toggling: saving === entry.skill_id,
      warning: entry.codex_enabled ? null : t("skills.codexDisabled"),
    };
  });
  return {
    items, scheduleSaved, loading: loading || saving !== null,
    error: failed ? t("flows.planningFailed") : "",
    refresh: () => setRevision((value) => value + 1),
  };
}
