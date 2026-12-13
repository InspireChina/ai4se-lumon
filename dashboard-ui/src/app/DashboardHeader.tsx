import { Check, ChevronRight, Globe, Palette } from "lucide-react";
import { useEffect, useId, useRef, useState, type KeyboardEvent } from "react";
import { Appearance, type useAccent } from "../features/settings/Appearance";
import { WorkspacePicker, type WorkspacePickerProps } from "../features/workspaces/WorkspacePicker";
import { DashboardIcon } from "../shared/DashboardIcon";
import { translate, useI18n } from "../shared/i18n";

type Control = "color" | "language" | "workspace";

interface DashboardHeaderProps extends WorkspacePickerProps {
  page: string;
  appearance: ReturnType<typeof useAccent>;
}

export function DashboardHeader({ page, appearance, ...picker }: DashboardHeaderProps): React.JSX.Element {
  const { t, locale, localeOptions, setLocale } = useI18n();
  const workspace = picker.workspaces.find(item => item.workspace_id === picker.selectedId);
  const workspaceName = workspace?.name ?? t("app.workspaceConsole");
  const workspaceLabel = workspace && workspace.health !== "ready"
    ? `${workspaceName} · ${t("picker.needsCheck")}`
    : workspaceName;
  const language = localeOptions.find(item => item.value === locale);
  const [open, setOpen] = useState<Control | null>(null);
  const actions = useRef<HTMLDivElement>(null);
  const menu = useRef<HTMLDivElement>(null);
  const menuId = useId();

  useEffect(() => {
    if (!open) return;
    const selected = menu.current?.querySelector<HTMLButtonElement>('[aria-checked="true"]');
    (selected ?? menu.current?.querySelector("button"))?.focus();

    function dismissOutside(event: PointerEvent) {
      if (event.target instanceof Node && !actions.current?.contains(event.target)) setOpen(null);
    }
    document.addEventListener("pointerdown", dismissOutside);
    return () => document.removeEventListener("pointerdown", dismissOutside);
  }, [open]);

  function close() {
    actions.current?.querySelector<HTMLButtonElement>('[aria-expanded="true"]')?.focus();
    setOpen(null);
  }

  function navigate(event: KeyboardEvent<HTMLDivElement>) {
    if (event.key === "Escape" || event.key === "Tab") {
      if (event.key === "Escape") event.preventDefault();
      close();
      return;
    }
    const items = Array.from(event.currentTarget.querySelectorAll("button"));
    const index = items.findIndex(item => item === event.target);
    // The default color spans the first row. Other colors are paired below it.
    const step = open === "color" && index > 0 ? 2 : 1;
    let next: number;
    if (event.key === "Home") next = 0;
    else if (event.key === "End") next = items.length - 1;
    else if (event.key === "ArrowDown") next = index + step < items.length ? index + step : 0;
    else if (event.key === "ArrowUp") next = index === 0 ? items.length - 1 : Math.max(0, index - step);
    else if (event.key === "ArrowRight") next = (index + 1) % items.length;
    else if (event.key === "ArrowLeft") next = (index + items.length - 1) % items.length;
    else return;
    event.preventDefault();
    items[next]?.focus();
  }

  function control(key: Control, label: string, current: string, icon: React.ReactNode, options: React.ReactNode) {
    const expanded = open === key;
    return <div className={`topbar-control topbar-${key}`}
      onBlur={event => {
        if (expanded && event.relatedTarget && !event.currentTarget.contains(event.relatedTarget)) setOpen(null);
      }}>
      <button className="topbar-trigger" type="button" aria-label={label} aria-description={current}
        aria-expanded={expanded} aria-haspopup="menu" aria-controls={expanded ? menuId : undefined}
        data-tooltip={`${label} · ${current}`}
        onClick={() => setOpen(expanded ? null : key)}
        onKeyDown={event => {
          if (event.key === "ArrowDown" || event.key === "ArrowUp") {
            event.preventDefault();
            setOpen(key);
          }
        }}>
        {icon}
      </button>
      {expanded && <div className="topbar-menu" ref={menu} role="menu" id={menuId} aria-label={label}
        onKeyDown={navigate} onClick={event => {
          if (event.target instanceof Element && event.target.closest("button")) close();
        }}>
        <div className="topbar-menu-title" aria-hidden="true">{label}</div>
        {options}
      </div>}
    </div>;
  }

  return <header className="topbar">
    <div className="topbar-page">
      <span title={workspaceLabel}>{workspaceLabel}</span>
      <ChevronRight size={14} aria-hidden="true" />
      <strong>{page}</strong>
    </div>
    <div ref={actions} className="topbar-actions">
      {control("color", t("settings.primaryColor"), t(`settings.${appearance.accent}`),
        <Palette size={20} aria-hidden="true" />, <Appearance {...appearance} />)}
      {control("language", t("language.label"), language ? t(language.labelKey) : locale,
        <Globe size={19} aria-hidden="true" />,
        localeOptions.map(({ value, labelKey }) =>
          <button type="button" key={value} role="menuitemradio" tabIndex={-1} aria-checked={value === locale}
            lang={value} onClick={() => setLocale(value)}>
            {translate(value, labelKey)}
            {value === locale && <Check size={16} aria-hidden="true" />}
          </button>
        ))}
      {control("workspace", t("picker.currentWorkspace"), workspaceLabel,
        <DashboardIcon name="workspace" size={20} />, <WorkspacePicker {...picker} />)}
    </div>
  </header>;
}
