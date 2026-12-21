import { RefreshCw, ShieldCheck, UserRound, UsersRound } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { dashboardApi } from "../../app/api";
import { useI18n } from "../../shared/i18n";
import type { AgentAccessEntry } from "../../shared/types";
import "./AgentAccessPanel.css";

type AccessTab = "user" | "group" | "pending";

export function AgentAccessPanel({ appId }: { appId: string }): React.JSX.Element {
  const { t, formatDate } = useI18n();
  const [entries, setEntries] = useState<AgentAccessEntry[]>([]);
  const [tab, setTab] = useState<AccessTab>("pending");
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState(false);
  const request = useRef(0);

  async function refresh(): Promise<void> {
    const id = ++request.current;
    setBusy(true);
    try {
      const list = await dashboardApi.getAgentAccess();
      if (id !== request.current) return;
      if (list.app_id !== appId) {
        setEntries([]);
        setError(true);
        return;
      }
      setEntries(list.entries);
      setError(false);
    } catch {
      if (id === request.current) setError(true);
    } finally {
      if (id === request.current) setBusy(false);
    }
  }

  useEffect(() => {
    void refresh();
    return () => { request.current += 1; };
  }, [appId]);

  async function change(entry: AgentAccessEntry, status: AgentAccessEntry["status"]): Promise<void> {
    setBusy(true);
    try {
      await dashboardApi.setAgentAccess(appId, entry, status);
      setEntries((items) => items.map((item) => item === entry ? { ...entry, status } : item));
      setError(false);
    } catch {
      setError(true);
    } finally {
      setBusy(false);
    }
  }

  const lists = {
    user: entries.filter((item) => item.status === "allowed" && item.kind === "user"),
    group: entries.filter((item) => item.status === "allowed" && item.kind === "group"),
    pending: entries.filter((item) => item.status === "pending"),
  };
  const ignored = entries.filter((item) => item.status === "ignored");
  const empty = { user: "access.noUsers", group: "access.noGroups", pending: "access.empty" } as const;

  function row(entry: AgentAccessEntry): React.JSX.Element {
    const Icon = entry.kind === "user" ? UserRound : UsersRound;
    return (
      <li key={entry.kind + entry.subject_id}>
        <span className="access-icon" title={t(`access.${entry.kind}`)}><Icon size={17} aria-hidden /></span>
        <div className="access-identity">
          <strong>{entry.name || entry.subject_id}</strong>
          <small>{entry.name && <code>{entry.subject_id} · </code>}{formatDate(entry.last_seen)}</small>
        </div>
        <div className="access-actions">
          {entry.status === "pending" ? <>
            <button className="button button-secondary" type="button" disabled={busy} onClick={() => void change(entry, "ignored")}>{t("access.ignore")}</button>
            <button className="button button-primary" type="button" disabled={busy} onClick={() => void change(entry, "allowed")}>{t("access.allow")}</button>
          </> : (
            <button className="button button-secondary" type="button" disabled={busy} onClick={() => void change(entry, "pending")}>
              {t(entry.status === "allowed" ? "access.revoke" : "access.restore")}
            </button>
          )}
        </div>
      </li>
    );
  }

  return (
    <section className="panel agent-access" aria-labelledby="agent-access-title" aria-busy={busy}>
      <div className="panel-heading">
        <h2 id="agent-access-title"><ShieldCheck size={19} aria-hidden />{t("access.title")}</h2>
        <button type="button" className="button button-secondary" disabled={busy} onClick={() => void refresh()}>
          <RefreshCw size={14} className={busy ? "spin" : ""} />{t("overview.refresh")}
        </button>
      </div>
      <div className="access-body">
        <div className="access-tabs">
          {(["user", "group", "pending"] as const).map((key) => (
            <button type="button" key={key} aria-pressed={tab === key} onClick={() => setTab(key)}>
              {t(`access.${key}`)} <span>{lists[key].length}</span>
            </button>
          ))}
        </div>
        {error && <p role="alert">{t("access.error")}</p>}
        {lists[tab].length > 0 ? <ul>{lists[tab].map(row)}</ul> : !error && <p role="status">{t(busy ? "access.loading" : empty[tab])}</p>}
        {tab === "pending" && ignored.length > 0 && (
          <details>
            <summary>{t("access.ignored")} ({ignored.length})</summary>
            <ul>{ignored.map(row)}</ul>
          </details>
        )}
        <p className="access-policy">{t("access.policy")}</p>
      </div>
    </section>
  );
}
