import { CircleAlert, CircleCheck, LoaderCircle, Minus, RefreshCw } from "lucide-react";
import { IconTile } from "../../shared/DashboardIcon";
import { useI18n } from "../../shared/i18n";
import type { SetupReport } from "../../shared/types";
import "./SetupChecklist.css";

interface SetupChecklistProps {
  variant?: "onboarding" | "settings";
  report: SetupReport | null;
  loading: boolean;
  error: string;
  onRefresh: () => void;
}

const tools: Record<string, string> = { gh: "GitHub CLI", codex: "Codex CLI", git: "Git", lark_cli: "Lark CLI" };

export function SetupChecklist({ variant, report, loading, error, onRefresh }: SetupChecklistProps): React.JSX.Element {
  const { t } = useI18n();
  const panel = variant === "settings";
  const states = {
    ready: t("setup.ready"), missing: t("setup.missing"), needs_login: t("setup.needsLogin"),
    incompatible: t("setup.incompatible"), error: t("setup.error"),
  };
  return <section className={panel ? "panel settings-panel setup-panel" : "setup-checklist"} aria-label={t("setup.title")} aria-busy={loading}>
    <div className={panel ? "panel-heading" : "setup-heading"}>
      {panel ? <div className="settings-title"><IconTile name="environment" /><h2>{t("setup.title")}</h2></div>
        : <strong>{t("setup.title")}</strong>}
      <button type="button" className="button button-secondary" disabled={loading} onClick={onRefresh}
        aria-label={t("setup.refresh")} title={panel ? t("setup.refresh") : undefined}>
        {loading ? <LoaderCircle size={14} className="spin" aria-hidden="true" /> : <RefreshCw size={14} aria-hidden="true" />}
        <span>{t("setup.refresh")}</span>
      </button>
    </div>
    {loading && !report && <p role="status">{t("setup.checking")}</p>}
    {error && <p role="alert">{error}</p>}
    {report && <ul>{report.checks.map((check) => <li key={check.name}>
      <div className="setup-check-state">
        <span className="setup-tool">
          {tools[check.name] ?? check.name}
          {check.required === false && <span> · {t("setup.optional")}</span>}
        </span>
        {panel ? <CheckStatus check={check} label={states[check.state]} />
          : <span className={check.state === "ready" ? "setup-ready" : "setup-pending"}>{states[check.state]}</span>}
      </div>
      {check.state !== "ready" && (check.action || check.documentation_url) && <div className="setup-action">
        {check.action && (check.action.startsWith("https://") ? <a href={check.action} target="_blank" rel="noreferrer">{t("setup.installGuide")}</a> : <code>{check.action}</code>)}
        {check.documentation_url && !check.action?.startsWith("https://") && <a href={check.documentation_url} target="_blank" rel="noreferrer">{t("setup.installGuide")}</a>}
      </div>}
    </li>)}</ul>}
  </section>;
}

function CheckStatus({ check, label }: { check: SetupReport["checks"][number]; label: string }) {
  const warning = { Icon: CircleAlert, tone: "warning" };
  const { Icon, tone } = {
    ready: { Icon: CircleCheck, tone: "ready" },
    missing: check.required === false ? { Icon: Minus, tone: "neutral" } : warning,
    needs_login: warning,
    incompatible: warning,
    error: { Icon: CircleAlert, tone: "danger" },
  }[check.state];
  return <span className={`status-pill status-${tone}`}><Icon size={13} aria-hidden="true" />{label}</span>;
}
