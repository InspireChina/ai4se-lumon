import { Check, Palette } from "lucide-react";
import { useLayoutEffect, useState } from "react";
import { useI18n } from "../../shared/i18n";

const colors = {
  violet: "#7945bd", indigo: "#5155c5", blue: "#1765b8",
  teal: "#08776e", rose: "#b33662", graphite: "#414e64",
};
type Accent = keyof typeof colors;
const defaultAccent: Accent = "violet";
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
  return <section className="panel appearance-panel">
    <h2 id="primary-color"><Palette size={18} />{t("settings.primaryColor")}</h2>
    <div className="color-options" role="radiogroup" aria-labelledby="primary-color">
      {options.map(key =>
        <label key={key} className="color-option">
          <input type="radio" name="accent" value={key} checked={accent === key} onChange={() => choose(key)} />
          <span style={{ backgroundColor: colors[key] }}>{accent === key && <Check size={15} strokeWidth={3} />}</span>
          {t(`settings.${key}`)}
        </label>
      )}
    </div>
  </section>;
}
