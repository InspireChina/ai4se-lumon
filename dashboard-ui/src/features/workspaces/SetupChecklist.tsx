import { useEffect, useState } from "react";
import { Check, Copy, CircleAlert, CircleCheck, LoaderCircle, Minus, RefreshCw } from "lucide-react";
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

const tools: Record<string, string> = { gh: "GitHub CLI", codex: "Codex CLI", git: "Git", lark_cli: "Lark CLI",
  twg: "TWG", chrome: "Chrome / Chromium", playwright_chromium: "Playwright Chromium" };

export function SetupChecklist({ variant, report, loading, error, onRefresh }: SetupChecklistProps): React.JSX.Element {
  const { t } = useI18n();
  const usage: Record<string, string> = {
    git: t("setup.git"), codex: t("setup.codex"), lark_cli: t("setup.lark"),
    twg: t("setup.twg"), chrome: t("setup.chrome"), playwright_chromium: t("setup.playwright"), gh: t("setup.gh"),
  };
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
    {report && <ul className="setup-tools">{report.checks.map(check => (
      <li key={check.name} id={`setup-${check.name}`} tabIndex={-1}>
        <span className="setup-tool">
          {tools[check.name] ?? check.name}
          {check.required === false && <span> · {t("setup.optional")}</span>}
        </span>
        <span className="setup-purpose">{usage[check.name]}</span>
        <CheckStatus check={check} label={states[check.state]} />
        {check.state !== "ready" && <SetupAction check={check} />}
      </li>
    ))}</ul>}
  </section>;
}

function SetupAction({ check }: { check: SetupReport["checks"][number] }) {
  const { t } = useI18n();
  const [copied, setCopied] = useState(false);
  useEffect(() => {
    if (!copied) return;
    const timer = window.setTimeout(() => setCopied(false), 2000);
    return () => window.clearTimeout(timer);
  }, [copied]);
  const { action, documentation_url } = check;
  const isLink = action?.startsWith("https://");
  const guide = isLink ? action : documentation_url;
  if (!action && !guide) return null;

  async function copy(command: string, code: HTMLElement | null) {
    try {
      await navigator.clipboard.writeText(command);
      setCopied(true);
    } catch {
      if (code) window.getSelection()?.selectAllChildren(code);
    }
  }

  return <div className="setup-action">
    {action && !isLink && <button type="button" className="setup-command"
      title={t(copied ? "setup.copied" : "setup.copy")}
      aria-label={t(copied ? "setup.copied" : "setup.copy") + " · " + tools[check.name]}
      onClick={event => void copy(action, event.currentTarget.querySelector("code"))}>
      <code>{action}</code>
      {copied ? <Check size={14} aria-hidden /> : <Copy size={14} aria-hidden />}
    </button>}
    {guide && (isLink || check.state !== "needs_login") &&
      <a href={guide} target="_blank" rel="noreferrer">{t("setup.installGuide")}</a>}
  </div>;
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
