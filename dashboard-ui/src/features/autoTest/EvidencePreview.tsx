import { ChevronLeft, ChevronRight, Download, X } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { dashboardApi } from "../../app/api";
import { useI18n } from "../../shared/i18n";
import type { AutoTestRun, AutoTestWorkbookSheet } from "../../shared/types";

export type EvidenceFile = {
  kind: AutoTestRun["artifacts"][number]["kind"];
  url: string;
  label: string;
  images?: { url: string; label: string }[];
};

export function EvidencePreview({ file, copy, onClose }: {
  file: EvidenceFile;
  copy: { download: string; previewLoading: string; previewFailed: string; previousImage: string; nextImage: string };
  onClose: () => void;
}): React.JSX.Element {
  const { t } = useI18n();
  const dialogRef = useRef<HTMLDialogElement>(null);
  const [sheets, setSheets] = useState<AutoTestWorkbookSheet[]>();
  const [sheetIndex, setSheetIndex] = useState(0);
  const [recordText, setRecordText] = useState<string>();
  const [failed, setFailed] = useState(false);
  const sheet = sheets?.[sheetIndex];
  const images = file.images ?? [file];
  const [index, setIndex] = useState(() => Math.max(0, images.findIndex(image => image.url === file.url)));
  const touch = useRef<number | undefined>(undefined);

  function move(offset: number): void {
    const next = index + offset;
    if (next < 0 || next >= images.length) return;
    setFailed(false);
    setIndex(next);
  }

  useEffect(() => {
    const dialog = dialogRef.current!;
    const opener = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    if (typeof dialog.showModal === "function") dialog.showModal();
    else dialog.setAttribute("open", "");
    return () => {
      if (dialog.open && typeof dialog.close === "function") dialog.close();
      if (opener?.isConnected) opener.focus();
    };
  }, []);

  useEffect(() => {
    if (file.kind !== "workbook") return;
    const controller = new AbortController();
    void dashboardApi.autoTestWorkbookPreview(file.url, controller.signal).then((next) => {
      if (!controller.signal.aborted) setSheets(next);
    }).catch(() => {
      if (!controller.signal.aborted) setFailed(true);
    });
    return () => controller.abort();
  }, [file.kind, file.url]);

  useEffect(() => {
    if (file.kind !== "record") return;
    const controller = new AbortController();
    void fetch(file.url + "?inline=true", { signal: controller.signal }).then(async (res) => {
      if (!res.ok) throw new Error(String(res.status));
      const text = await res.text();
      let formatted = text;
      try {
        formatted = JSON.stringify(JSON.parse(text), null, 2);
      } catch {
        // Keep raw UTF-8 text when formatting fails.
      }
      if (!controller.signal.aborted) setRecordText(formatted);
    }).catch(() => {
      if (!controller.signal.aborted) setFailed(true);
    });
    return () => controller.abort();
  }, [file.kind, file.url]);

  if (file.kind === "screenshot") {
    const image = images[index];
    return <dialog className="auto-test-lightbox" ref={dialogRef} aria-label={image.label}
      onCancel={event => { event.preventDefault(); onClose(); }}
      onClick={event => { if (event.target === event.currentTarget) onClose(); }}
      onTouchStart={event => { touch.current = event.touches.length === 1 ? event.touches[0].clientX : undefined; }}
      onTouchEnd={event => {
        if (touch.current === undefined) return;
        const distance = touch.current - event.changedTouches[0].clientX;
        touch.current = undefined;
        if (Math.abs(distance) > 60) move(Math.sign(distance));
      }}
      onKeyDown={event => {
        if (event.key === "ArrowLeft") move(-1);
        if (event.key === "ArrowRight") move(1);
      }}>
      <button type="button" aria-label={t("app.close")} onClick={onClose} autoFocus><X /></button>
      {images.length > 1 && <>
        <button type="button" aria-label={copy.previousImage} disabled={!index} onClick={() => move(-1)}>
          <ChevronLeft />
        </button>
        <button type="button" aria-label={copy.nextImage} disabled={index === images.length - 1} onClick={() => move(1)}>
          <ChevronRight />
        </button>
      </>}
      {failed ? <p role="alert">{copy.previewFailed}</p> :
        <img key={image.url} src={image.url + "?inline=true"} alt={image.label} onError={() => setFailed(true)} />}
    </dialog>;
  }

  const src = file.url + "?inline=true";
  return <dialog ref={dialogRef} className="auto-test-preview" aria-labelledby="auto-test-preview-title"
    onCancel={(event) => { event.preventDefault(); onClose(); }}
    onClick={(event) => { if (event.target === event.currentTarget) onClose(); }}>
    <header className="auto-test-preview-header">
      <h2 id="auto-test-preview-title">{file.label}</h2>
      <a className="auto-test-file-action" download href={file.url} aria-label={copy.download} title={copy.download}>
        <Download size={17} aria-hidden="true" />
      </a>
      <button className="auto-test-file-action" type="button" aria-label={t("app.close")} title={t("app.close")}
        onClick={onClose} autoFocus><X size={19} aria-hidden="true" /></button>
    </header>
    {failed ? <p className="auto-test-preview-message" role="alert">{copy.previewFailed}</p>
      : file.kind === "video" ? (
        <video className="auto-test-preview-media" src={src} aria-label={file.label} controls playsInline
          preload="metadata" onError={() => setFailed(true)} />
      ) : file.kind === "record" ? (
        recordText !== undefined
          ? <pre className="auto-test-record-json" tabIndex={0}>{recordText}</pre>
          : <p className="auto-test-preview-message" role="status">{copy.previewLoading}</p>
      ) : sheet ? (
        <>
          <div className="auto-test-sheet-switch">
            {sheets?.map(({ name }, index) => <button key={name} type="button" aria-pressed={index === sheetIndex}
              onClick={() => setSheetIndex(index)}>{name}</button>)}
          </div>
          <div key={sheet.name} className="auto-test-sheet-scroll" role="region" aria-label={sheet.name} tabIndex={0}>
            <table aria-label={sheet.name}>
              <thead><tr>{sheet.rows[0]?.map((cell, index) => <th key={index} scope="col">{cell}</th>)}</tr></thead>
              <tbody>{sheet.rows.slice(1).map((row, index) => (
                <tr key={index}>{row.map((cell, column) => <td key={column}>{cell}</td>)}</tr>
              ))}</tbody>
            </table>
          </div>
        </>
      ) : <p className="auto-test-preview-message" role="status">{copy.previewLoading}</p>}
  </dialog>;
}
