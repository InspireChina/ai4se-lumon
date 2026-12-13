import { Check } from "lucide-react";
import { useLayoutEffect, useState } from "react";
import { useI18n } from "../../shared/i18n";

const colors = {
  orange: "#f87f2e",
  violet: "#7945bd", indigo: "#5155c5", blue: "#1765b8",
  teal: "#08776e", rose: "#b33662", graphite: "#414e64",
};
type Accent = keyof typeof colors;
const defaultAccent: Accent = "orange";
const options = Object.keys(colors) as Accent[];
const storageKey = "lumon.accent";

function savedAccent(): Accent {
  try {
    const saved = localStorage.getItem(storageKey);
    return options.find(key => key === saved) ?? defaultAccent;
  } catch {
    return defaultAccent;
  }
}

export function useAccent() {
  const [accent, setAccent] = useState(savedAccent);
  useLayoutEffect(() => {
    document.documentElement.dataset.accent = accent;
    document.documentElement.style.setProperty("--accent", colors[accent]);
  }, [accent]);

  function choose(color: Accent): void {
    setAccent(color);
    try {
      localStorage.setItem(storageKey, color);
    } catch {
      // Keep the selected color for this session when storage is disabled.
    }
  }
  return { accent, choose };
}

export function Appearance({ accent, choose }: ReturnType<typeof useAccent>): React.JSX.Element {
  const { t } = useI18n();
  return <div className="color-options" role="none">
    {options.map(key =>
      <button key={key} type="button" role="menuitemradio" tabIndex={-1} value={key}
        aria-checked={accent === key} onClick={() => choose(key)}>
        <span className="color-swatch" style={{ backgroundColor: colors[key] }}>
          {accent === key && <Check size={14} strokeWidth={3} aria-hidden="true" />}
        </span>
        {t(`settings.${key}`)}
      </button>
    )}
  </div>;
}
