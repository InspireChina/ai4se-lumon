import { Check, ChevronDown, ListFilter, LoaderCircle, Search } from "lucide-react";
import { useId, useLayoutEffect, useRef, useState, type KeyboardEvent } from "react";
import { DashboardIcon } from "../../shared/DashboardIcon";
import { useI18n } from "../../shared/i18n";

type PickerProps = {
  label: string;
  value: string;
  disabled?: boolean;
  onChange: (value: string) => void;
} & (
  | { kind: "branch"; branches: string[]; loading: boolean; onOpen: () => void }
  | { kind: "filter"; filters: { id: string; label: string; count: number }[] }
);

export function RepositoryPicker(props: PickerProps): React.JSX.Element {
  const { t } = useI18n();
  const id = useId();
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const trigger = useRef<HTMLButtonElement>(null);
  const popup = useRef<HTMLDivElement>(null);
  const active = props.kind === "filter" && props.value !== "all";
  const text = props.kind === "branch" ? props.value
    : props.filters.find(item => item.id === props.value)?.label ?? props.label;

  useLayoutEffect(() => {
    if (!open) return;
    const button = trigger.current!;
    const panel = popup.current!;
    const rect = button.getBoundingClientRect();
    const above = rect.top - (document.querySelector(".topbar")?.getBoundingClientRect().bottom ?? 0);
    const below = window.innerHeight - rect.bottom;
    if (below < 320 && above > below) panel.classList.add("opens-up");
    panel.style.maxHeight = `${Math.max(120, Math.max(above, below) - 16)}px`;
    panel.querySelector<HTMLElement>('input, [aria-pressed="true"]')?.focus({ preventScroll: true });

    function dismiss(event: Event) {
      if (event.target instanceof Node && !panel.contains(event.target) && !button.contains(event.target)) {
        setOpen(false);
      }
    }
    document.addEventListener("pointerdown", dismiss);
    document.addEventListener("focusin", dismiss);
    return () => {
      document.removeEventListener("pointerdown", dismiss);
      document.removeEventListener("focusin", dismiss);
    };
  }, [open]);

  function toggle() {
    if (!open) {
      setQuery("");
      if (props.kind === "branch") props.onOpen();
    }
    setOpen(!open);
  }

  function close() {
    setOpen(false);
    trigger.current?.focus({ preventScroll: true });
  }

  function navigate(event: KeyboardEvent<HTMLDivElement>) {
    if (event.nativeEvent.isComposing) return;
    if (event.key === "Escape") {
      event.preventDefault();
      close();
      return;
    }
    const choices = [...event.currentTarget.querySelectorAll("button")];
    if (!choices.length) return;
    if (event.key === "Enter" && event.target instanceof HTMLInputElement) {
      event.preventDefault();
      choices[0]?.click();
      return;
    }
    if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return;
    event.preventDefault();
    const index = choices.findIndex(option => option === event.target);
    if (event.key === "ArrowUp" && index === 0 && props.kind === "branch") {
      event.currentTarget.querySelector("input")?.focus();
      return;
    }
    const next = event.key === "ArrowDown" ? index + 1 : index - 1;
    choices[next < 0 ? choices.length - 1 : next % choices.length].focus();
  }

  function option(value: string, label: string, count?: number) {
    const selected = props.value === value;
    return <button key={value} type="button" aria-pressed={selected} disabled={props.disabled}
      onClick={() => { close(); props.onChange(value); }}>
      {props.kind === "branch" && <DashboardIcon name="branch" size={14} />}
      <span>{label}</span>
      {count !== undefined && <span className="repository-option-count">{count}</span>}
      {selected && <Check size={14} aria-hidden="true" />}
    </button>;
  }

  const term = query.trim().toLowerCase();
  const matches = open && props.kind === "branch"
    ? props.branches.filter(name => name.toLowerCase().includes(term)) : [];

  return <div className={`repository-picker repository-${props.kind}-picker`}>
    <button className={active ? "repository-trigger is-filtered" : "repository-trigger"} ref={trigger} type="button" title={text}
      aria-label={props.label} aria-description={text} aria-haspopup="dialog" aria-expanded={open}
      aria-controls={open ? id : undefined} disabled={props.disabled} onClick={toggle}
      onKeyDown={event => {
        if (open && event.key === "Escape") close();
        if (!open && (event.key === "ArrowDown" || event.key === "ArrowUp")) {
          event.preventDefault();
          toggle();
        }
      }}>
      {props.kind === "branch" ? <DashboardIcon name="branch" size={14} /> : <ListFilter size={16} aria-hidden="true" />}
      {props.kind === "branch" ? <span>{text}</span> : <>
        <span className="repository-filter-text">{active ? text : props.label}</span>
        {active && <span className="repository-filter-compact">{props.label} 1</span>}
      </>}
      {props.kind === "branch" && <ChevronDown size={13} aria-hidden="true" />}
    </button>
    {open && <div className="repository-options" role="dialog" aria-label={props.label} id={id} ref={popup} onKeyDown={navigate}>
      {props.kind === "filter" ? props.filters.map(item => option(item.id, item.label, item.count)) : <>
        <label className="repository-search-input">
          <Search size={15} aria-hidden="true" />
          <input type="search" aria-label={t("repository.findBranch")} placeholder={t("repository.findBranch")}
            value={query} onChange={event => setQuery(event.target.value)} />
        </label>
        <div className="repository-branches" aria-busy={props.loading}>
          {matches.map(name => option(name, name))}
          {props.loading && <div role="status"><LoaderCircle className="spin" size={14} />{t("access.loading")}</div>}
          {!props.loading && !matches.length && <div role="status">{t("repository.noBranches")}</div>}
        </div>
      </>}
    </div>}
  </div>;
}
