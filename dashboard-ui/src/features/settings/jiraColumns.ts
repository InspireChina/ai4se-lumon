import { useEffect, useState } from "react";
import { dashboardApi } from "../../app/api";
import type { JiraColumn } from "../../shared/types";

export function useJiraColumns(workspaceId: string, site: string, project: string) {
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

export type JiraColumns = ReturnType<typeof useJiraColumns>;
