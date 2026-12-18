import { useEffect, useState } from "react";
import { dashboardApi } from "../../app/api";
import type { JiraColumn, JiraSettings } from "../../shared/types";

export function useJiraColumns(workspaceId: string, site: string, project: string, twgReady = true): JiraColumns {
  const [revision, reload] = useState(0);
  const [lookup, setLookup] = useState<{ scope: string; columns: JiraColumn[] | null }>();
  const scope = site && project && twgReady ? `${workspaceId}/${site}/${project}/${revision}` : "";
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
    twgBlocked: Boolean(site && project && !twgReady),
    source: scope ? { site, project } : undefined,
    configured: Boolean(scope),
    columns: lookup?.scope === scope ? lookup.columns : undefined,
    retry: () => reload(value => value + 1),
  };
}

export interface JiraColumns {
  twgBlocked?: boolean;
  source?: JiraSettings;
  configured: boolean;
  columns: JiraColumn[] | null | undefined;
  retry: () => void;
}
