import { CheckCircle2, Download, FolderOpen, X } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { ApiError, dashboardApi } from "../../app/api";
import { useI18n } from "../../shared/i18n";
import { downloadExport, exportReport, type ExportOptions, type ExportReport } from "./workspaceExportApi";
import "./WorkspaceExport.css";

export function WorkspaceExportButton({ workspaceId }: { workspaceId: string }): React.JSX.Element {
  const { t } = useI18n();
  const [open, setOpen] = useState(false);
  const trigger = useRef<HTMLButtonElement>(null);
  return <>
    <button type="button" className="button button-secondary" ref={trigger} aria-haspopup="dialog" onClick={() => setOpen(true)}>
      <Download size={16} aria-hidden />{t("export.title")}
    </button>
    {open && <ExportDialog workspaceId={workspaceId} close={() => {
      setOpen(false);
      trigger.current?.focus();
    }} />}
  </>;
}

function ExportDialog({ workspaceId, close }: { workspaceId: string; close: () => void }): React.JSX.Element {
  const { t } = useI18n();
  const dialog = useRef<HTMLDialogElement>(null);
  const [folder, setFolder] = useState("");
  const [excluded, setExcluded] = useState("");
  const [preview, setPreview] = useState<ExportOptions | null>({ exclude: [] });
  const [report, setReport] = useState<ExportReport | null>(null);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const output = folder.trim() || undefined;
  const options = { output, exclude: excluded.split(/[\s,，]+/).filter(Boolean) };

  useEffect(() => {
    const element = dialog.current!;
    if (element.showModal) element.showModal();
    else element.open = true;
    return () => { if (element.open) element.close?.(); };
  }, []);

  useEffect(() => {
    if (!preview) return;
    const controller = new AbortController();
    void exportReport(workspaceId, preview, true, controller.signal)
      .then((next) => { if (!controller.signal.aborted) setReport(next); })
      .catch((reason: unknown) => {
        if (!controller.signal.aborted) setError(reason instanceof ApiError ? reason.message : t("app.dashboardRequestFailed"));
      });
    return () => controller.abort();
  }, [preview, workspaceId, t]);

  function reset(next: ExportOptions | null = null): void {
    setPreview(next);
    setReport(null);
    setError("");
  }

  function dismiss(): void {
    dialog.current?.close?.();
    close();
  }

  async function run(action: "browse" | "export"): Promise<void> {
    setPending(true);
    try {
      if (action === "browse") {
        const selection = await dashboardApi.selectWorkspaceFolder();
        if (selection.path && !selection.cancelled) {
          setFolder(selection.path);
          reset({ ...options, output: selection.path });
        }
      } else if (output) {
        setReport(await exportReport(workspaceId, options, false));
      } else {
        await downloadExport(workspaceId, options.exclude);
      }
    } catch (reason) {
      reset();
      setError(reason instanceof ApiError ? reason.message : t("app.dashboardRequestFailed"));
    } finally {
      setPending(false);
    }
  }

  const checking = Boolean(preview && !report && !error);
  return <dialog ref={dialog} className="workspace-map-dialog workspace-export" aria-labelledby="export-title"
    onCancel={(event) => { event.preventDefault(); dismiss(); }}>
    <header className="workspace-map-dialog-heading">
      <h3 id="export-title">{t("export.title")}</h3>
      <button type="button" className="workspace-map-dialog-close" aria-label={t("app.close")} onClick={dismiss}><X size={16} /></button>
    </header>
    <form className="workspace-map-dialog-body" aria-busy={pending || checking}
      onSubmit={(event) => { event.preventDefault(); reset(options); }}>
      <div>
        <label htmlFor="export-folder">{t("export.destination")}</label>
        <div className="workspace-export-folder">
          <input id="export-folder" value={folder} placeholder={t("export.downloadHint")} disabled={pending}
            onChange={(event) => { setFolder(event.target.value); reset(); }} />
          <button type="button" className="button button-secondary" disabled={pending} onClick={() => void run("browse")}
            aria-label={t("onboarding.chooseFolder")} title={t("onboarding.chooseFolder")}><FolderOpen size={16} /></button>
        </div>
      </div>
      <div>
        <label htmlFor="export-exclude">{t("export.exclude")}</label>
        <input id="export-exclude" value={excluded} placeholder={t("export.excludeHint")} disabled={pending}
          onChange={(event) => { setExcluded(event.target.value); reset(); }} />
      </div>
      {error && <div className="workspace-export-error" role="alert">{error}</div>}
      <div role="status" className="workspace-export-status">
        {checking && t("export.checking")}
        {report?.safe && <><CheckCircle2 size={15} aria-hidden />{t(report.dry_run ? "export.safe" : "export.done")}</>}
      </div>
      {report && <ul className="workspace-export-files" aria-label={t("export.preview")} tabIndex={0}>
        {(["remove", "update", "create", "unchanged"] as const).map((action) =>
          report[action].map((path) => <li key={path}>
            <span className={action}>{t(`export.${action}`)}</span>
            <code>{path}</code>
          </li>))}
      </ul>}
      <footer>
        <button className="button button-secondary" type="submit" disabled={pending || checking}>{t("export.preview")}</button>
        <button className="button button-primary" type="button" disabled={pending || !report?.dry_run || !report.safe}
          onClick={() => void run("export")}>{t(output ? "export.write" : "export.download")}</button>
      </footer>
    </form>
  </dialog>;
}
