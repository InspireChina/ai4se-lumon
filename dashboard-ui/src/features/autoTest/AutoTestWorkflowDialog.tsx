import { LoaderCircle, Maximize2, Minimize2, Save, X } from "lucide-react";
import { useEffect, useId, useRef, useState } from "react";
import { ApiError, dashboardApi } from "../../app/api";
import { useI18n } from "../../shared/i18n";
import type { AutoTestWorkflow } from "../../shared/types";
import { useWorkflowPreview } from "./workflowPreview";

const labels = {
  en: {
    default: "Default", custom: "Custom", reset: "Reset to default", confirmReset: "Reset to the default workflow?", restored: "Restored default workflow",
    title: "Auto Test workflow",
    preview: "Sequence diagram",
    rendering: "Rendering preview…",
    syntax: "Could not render the sequence. Check the PlantUML syntax.",
    discard: "Discard unsaved workflow changes?",
    actualSize: "Actual size",
    fitWidth: "Fit width",
    expand: "Expand diagram",
    collapse: "Collapse diagram",
  },
  "zh-CN": {
    default: "默认", custom: "已自定义", reset: "恢复默认", confirmReset: "恢复默认流程？", restored: "已恢复默认流程",
    title: "Auto Test 流程",
    preview: "时序图",
    rendering: "正在生成预览…",
    syntax: "无法显示时序图。请检查 PlantUML 语法。",
    discard: "放弃未保存的流程更改？",
    actualSize: "实际大小",
    fitWidth: "适合宽度",
    expand: "展开时序图",
    collapse: "收起时序图",
  },
  "zh-TW": {
    default: "預設", custom: "已自訂", reset: "恢復預設", confirmReset: "恢復預設流程？", restored: "已恢復預設流程",
    title: "Auto Test 流程",
    preview: "循序圖",
    rendering: "正在產生預覽…",
    syntax: "無法顯示循序圖。請檢查 PlantUML 語法。",
    discard: "放棄未儲存的流程變更？",
    actualSize: "實際大小",
    fitWidth: "符合寬度",
    expand: "展開循序圖",
    collapse: "收合循序圖",
  },
};

export function AutoTestWorkflowDialog({ workspaceId, onClose }: {
  workspaceId: string;
  onClose: () => void;
}): React.JSX.Element {
  const { locale, t } = useI18n();
  const copy = labels[locale];
  const dialog = useRef<HTMLDialogElement>(null);
  const expandButton = useRef<HTMLButtonElement>(null);
  const id = useId();
  const [saved, setSaved] = useState<AutoTestWorkflow>();
  const [draft, setDraft] = useState("");
  const [error, setError] = useState<string>();
  const [saving, setSaving] = useState(false);
  const [saveConfirmed, setSaveConfirmed] = useState(false);
  const [restored, setRestored] = useState(false);
  const [fitWidth, setFitWidth] = useState(true);
  const [expanded, setExpanded] = useState(false);
  const expandLabel = expanded ? copy.collapse : copy.expand;
  const ExpandIcon = expanded ? Minimize2 : Maximize2;
  const dirty = saved !== undefined && draft !== saved.source;
  const { preview, failure } = useWorkflowPreview(workspaceId, saved ? draft : undefined);
  const currentPreview = preview?.source === draft && !failure;
  const canSave = saved && (dirty || !saved.saved) && currentPreview && !saving;

  useEffect(() => {
    const element = dialog.current!;
    const opener = document.activeElement;
    if (typeof element.showModal === "function") element.showModal();
    else element.setAttribute("open", "");
    return () => {
      if (element.open && typeof element.close === "function") element.close();
      if (opener instanceof HTMLElement && opener.isConnected) opener.focus();
    };
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    void dashboardApi.autoTestWorkflow(workspaceId, controller.signal).then((workflow) => {
      if (controller.signal.aborted) return;
      setSaved(workflow);
      setDraft(workflow.source);
      setError(undefined);
    }).catch((reason: unknown) => {
      if (!controller.signal.aborted) {
        setError(reason instanceof ApiError ? reason.message : t("app.dashboardRequestFailed"));
      }
    });
    return () => controller.abort();
  }, [workspaceId, t]);

  function close(): void {
    if (!saving && (!dirty || window.confirm(copy.discard))) onClose();
  }

  function cancel(event: React.SyntheticEvent<HTMLDialogElement>): void {
    event.preventDefault();
    if (expanded) {
      setExpanded(false);
      expandButton.current?.focus();
    } else {
      close();
    }
  }

  function edit(source: string): void {
    setDraft(source);
    setError(undefined);
    setSaveConfirmed(false);
    setRestored(false);
  }

  async function save(): Promise<void> {
    if (!saved || !canSave) return;
    setSaving(true);
    setError(undefined);
    try {
      const updated = await dashboardApi.saveAutoTestWorkflow(workspaceId, draft, saved.revision);
      setSaved(updated);
      setDraft(updated.source);
      setSaveConfirmed(true);
      setRestored(false);
    } catch (reason) {
      setError(reason instanceof ApiError ? reason.message : t("app.dashboardRequestFailed"));
    } finally {
      setSaving(false);
    }
  }

  async function reset(): Promise<void> {
    if (!saved || !window.confirm(copy.confirmReset)) return;
    setSaving(true);
    setError(undefined);
    try {
      const updated = await dashboardApi.resetAutoTestWorkflow(workspaceId, saved.revision);
      setSaved(updated);
      setDraft(updated.source);
      setRestored(true);
      setSaveConfirmed(false);
    } catch (reason) {
      setError(reason instanceof ApiError ? reason.message : t("app.dashboardRequestFailed"));
    } finally {
      setSaving(false);
    }
  }

  return <dialog ref={dialog} className={`auto-test-preview auto-test-workflow${expanded ? " is-expanded" : ""}`}
    aria-labelledby={id} onCancel={cancel} onKeyDown={(event) => {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "s" && canSave) {
        event.preventDefault();
        void save();
      }
    }}>
    <header className="auto-test-preview-header">
      <h2 id={id}>{copy.title}</h2>
      {saved && <span className="status-pill status-neutral">{saved.saved ? copy.custom : copy.default}</span>}
      <button className="auto-test-file-action" type="button" aria-label={t("app.close")}
        title={t("app.close")} onClick={close} disabled={saving} autoFocus>
        <X size={19} aria-hidden="true" />
      </button>
    </header>
    {saved ? (
      <div id={id + "-panels"} className="auto-test-workflow-panels">
        <div className="auto-test-workflow-source" hidden={expanded}>
          <label htmlFor={id + "-source"}>PlantUML</label>
          <textarea id={id + "-source"} className="text-input mono" value={draft}
            onChange={(event) => edit(event.target.value)}
            disabled={saving} maxLength={16000} spellCheck={false} autoCapitalize="off"
            aria-invalid={failure ? true : undefined}
            aria-describedby={failure ? id + "-problem" : undefined} />
        </div>
        <div className="auto-test-workflow-preview">
          <div className="auto-test-workflow-preview-heading">
            <h3 id={id + "-preview"}>{copy.preview}</h3>
            {preview && <div className="auto-test-workflow-preview-controls">
              <button type="button" className="button button-secondary"
                aria-controls={id + "-image"} onClick={() => setFitWidth((current) => !current)}>
                {fitWidth ? copy.actualSize : copy.fitWidth}
              </button>
              <button ref={expandButton} type="button" className="button button-secondary"
                aria-expanded={expanded} aria-controls={id + "-panels"} aria-label={expandLabel}
                title={expandLabel} onClick={() => setExpanded((current) => !current)}>
                <ExpandIcon size={15} aria-hidden="true" />
              </button>
            </div>}
          </div>
          {failure ? <p id={id + "-problem"} role="alert">{failure.detail ?? copy.syntax}</p>
            : !currentPreview && <p role="status">{copy.rendering}</p>}
          <div id={id + "-image"} className={fitWidth ? "auto-test-workflow-image" : "auto-test-workflow-image is-actual"}
            role="region" aria-labelledby={id + "-preview"} tabIndex={0}>
            {preview && <img src={preview.url} alt={copy.preview} />}
          </div>
        </div>
      </div>
    ) : !error && <p className="auto-test-preview-message" role="status">{t("resources.loading")}</p>}
    <footer className="auto-test-workflow-actions">
      {error ? <p role="alert">{error}</p>
        : <span role="status">{dirty ? t("settings.unsaved") : restored ? copy.restored : saveConfirmed ? t("flows.saved") : ""}</span>}
      {saved?.saved && <button className="button button-secondary" type="button" disabled={saving} onClick={() => void reset()}>{copy.reset}</button>}
      <button className="button button-primary" type="button" disabled={!canSave} onClick={() => void save()}>
        {saving ? <LoaderCircle size={16} className="spin" aria-hidden="true" /> : <Save size={16} aria-hidden="true" />}
        {t("flows.save")}
      </button>
    </footer>
  </dialog>;
}
