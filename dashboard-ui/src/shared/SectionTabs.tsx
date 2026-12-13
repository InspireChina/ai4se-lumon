import { useId, type ReactNode } from "react";
import type { LucideIcon } from "lucide-react";

interface Section<T extends string> {
  id: T;
  label: string;
  icon?: LucideIcon;
  count?: number;
  dirty?: boolean;
  content: ReactNode;
}

export function SectionTabs<T extends string>({ label, items, selected, onChange }: {
  label: string;
  items: Section<T>[];
  selected: T;
  onChange: (id: T) => void;
}): React.JSX.Element {
  const prefix = useId();
  const active = items.find(item => item.id === selected) ?? items[0];
  return <>
    <div className="section-tabs" role="tablist" aria-label={label}>
      {items.map(({ id, label, icon: Icon, count, dirty }, index) => (
        <button key={id} type="button" role="tab" id={prefix + "-tab-" + id}
          aria-selected={id === active.id} aria-controls={prefix + "-" + id}
          tabIndex={id === active.id ? 0 : -1}
          onClick={() => onChange(id)}
          onKeyDown={(event) => {
            const last = items.length - 1;
            const destinations: Record<string, number> = {
              ArrowRight: index === last ? 0 : index + 1, ArrowLeft: index === 0 ? last : index - 1, Home: 0, End: last,
            };
            const next = destinations[event.key];
            if (next === undefined) return;
            event.preventDefault();
            onChange(items[next].id);
            document.getElementById(prefix + "-tab-" + items[next].id)?.focus();
          }}>
          {Icon && <Icon size={16} aria-hidden="true" />}{label}
          {count !== undefined && <span className="section-count">{count}</span>}
          {dirty && <span className="section-changed" />}
        </button>
      ))}
    </div>
    {items.map(({ id, content }) => (
      <div key={id} role="tabpanel" className="section-body" id={prefix + "-" + id}
        aria-labelledby={prefix + "-tab-" + id} hidden={id !== active.id}>
        {content}
      </div>
    ))}
  </>;
}
