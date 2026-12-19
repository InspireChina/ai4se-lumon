import { AlertCircle, ArrowUpRight, LoaderCircle, Search } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { dashboardApi } from "../../app/api";
import { useI18n } from "../../shared/i18n";
import type { JiraSettings, JqlPreviewResult } from "../../shared/types";

const errors = {
  configuration: "settings.needJira", missing: "settings.twgMissing", login: "settings.twgLogin",
  permission: "settings.previewDenied", syntax: "settings.previewSyntax", timeout: "settings.previewTimeout",
  unavailable: "settings.previewError",
} as const;

export function JqlPreview({ workspaceId, source, jql, actions }: {
  workspaceId: string;
  source?: JiraSettings;
  jql: string;
  actions?: React.ReactNode;
}) {
  const { t } = useI18n();
  const request = useRef<AbortController | null>(null);
  const [pending, setPending] = useState(false);
  const [result, setResult] = useState<JqlPreviewResult>();

  useEffect(() => {
    setResult(undefined);
    setPending(false);
    return () => request.current?.abort();
  }, [workspaceId, source?.site, source?.project, jql]);

  async function preview() {
    const controller = new AbortController();
    request.current = controller;
    setPending(true);
    setResult(undefined);
    try {
      const matches = await dashboardApi.previewJql(workspaceId, jql, controller.signal);
      if (!controller.signal.aborted) setResult(matches);
    } catch {
      if (!controller.signal.aborted) setResult({ issues: [], error: "unavailable" });
    } finally {
      if (!controller.signal.aborted) setPending(false);
    }
  }

  return <div className="jql-preview">
    <button type="button" className="button button-secondary" disabled={!source || !jql.trim() || pending}
      onClick={() => void preview()}>
      {pending ? <LoaderCircle size={14} className="spin" aria-hidden /> : <Search size={14} aria-hidden />}
      {t(pending ? "settings.previewing" : "settings.preview")}
    </button>
    {actions}
    {result?.error && <span role="alert"><AlertCircle size={15} aria-hidden />{t(errors[result.error])}</span>}
    {result && !result.error && source && <>
      <span role="status">{result.issues.length ? <>
        <strong>{t("settings.previewCount", { count: result.issues.length })}</strong>
        {t("settings.previewScope")}
      </> : t("settings.previewEmpty")}</span>
      {result.issues.length > 0 && <ul>
        {result.issues.map(issue => <li key={issue.key}>
          <a href={`https://${source.site}/browse/${issue.key}`} target="_blank" rel="noreferrer">{issue.key}<ArrowUpRight size={13} aria-hidden /></a>
          <span>{issue.summary}</span>
        </li>)}
      </ul>}
    </>}
  </div>;
}
