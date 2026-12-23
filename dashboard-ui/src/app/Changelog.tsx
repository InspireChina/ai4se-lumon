import { BookOpen, ChevronRight, X } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { useI18n } from "../shared/i18n";
import { changelog } from "./changelogEntries";
import "./changelog.css";

const labels = {
  en: { title: "Changelog", jump: "Jump to version", current: "Current", first: "First released" },
  "zh-CN": { title: "更新日志", jump: "跳至版本", current: "当前版本", first: "首次发布" },
  "zh-TW": { title: "更新日誌", jump: "跳至版本", current: "目前版本", first: "首次發布" },
};

export function Changelog({ version }: { version: string | null }) {
  const { locale, t } = useI18n();
  const copy = labels[locale];
  const dialog = useRef<HTMLDialogElement>(null);
  const [open, setOpen] = useState(false);
  const current = version?.split(".").slice(0, 2).join(".");
  const date = new Intl.DateTimeFormat(locale, { dateStyle: "medium", timeZone: "UTC" });

  useEffect(() => {
    if (open) dialog.current?.showModal();
  }, [open]);

  function jumpTo(series: string) {
    const heading = document.getElementById(`series-${series}`);
    heading?.focus({ preventScroll: true });
    heading?.scrollIntoView({ block: "start" });
  }

  return <>
    <button type="button" className="sidebar-version" title={copy.title}
      aria-label={version ? `${copy.title} · v${version}` : copy.title} aria-haspopup="dialog"
      onClick={() => setOpen(true)}>
      <BookOpen className="sidebar-version-icon" size={17} aria-hidden="true" />
      <span className="sidebar-version-number">{version ? `v${version}` : copy.title}</span>
      <span className="sidebar-version-label">{copy.title}</span>
      <ChevronRight size={13} aria-hidden="true" />
    </button>
    {open && createPortal(
      <dialog className="changelog" ref={dialog} aria-labelledby="changelog-title"
        onClose={() => setOpen(false)}
        onClick={event => { if (event.target === event.currentTarget) dialog.current?.close(); }}>
        <header>
          <h2 id="changelog-title">{copy.title}</h2>
          <select aria-label={copy.jump} value="" onChange={event => jumpTo(event.target.value)}>
            <option value="" disabled>{copy.jump}</option>
            {changelog.map(({ version }) => <option key={version} value={version}>v{version}</option>)}
          </select>
          <button type="button" className="icon-button" aria-label={t("app.close")} onClick={() => dialog.current?.close()}>
            <X size={17} aria-hidden="true" />
          </button>
        </header>
        <div className="changelog-list">
          {changelog.map(series => <section key={series.version} aria-labelledby={`series-${series.version}`}>
            <h3 id={`series-${series.version}`} tabIndex={-1}>
              v{series.version}
              {series.version === current && <span aria-current="true">{copy.current}</span>}
              <time dateTime={series.firstReleased} title={copy.first}>{date.format(new Date(series.firstReleased))}</time>
            </h3>
            <ul>
              {series.highlights.map(item => <li key={item.en}>{item[locale]}</li>)}
            </ul>
          </section>)}
        </div>
      </dialog>, document.body,
    )}
  </>;
}
