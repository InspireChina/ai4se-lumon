import { ChevronDown, ChevronRight, CornerDownRight, ExternalLink, ListFilter, LoaderCircle, MessageSquare, RefreshCw, Search, Send, UserRound, UsersRound } from "lucide-react";
import { useEffect, useId, useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { ApiError, dashboardApi } from "../../app/api";
import { formatSeconds } from "../../shared/duration";
import { useI18n } from "../../shared/i18n";
import type { ChatInteraction, ChatInteractionDetail, ChatInteractionPage, ChatKind } from "../../shared/types";
import "./ChatHistoryPage.css";

export function ChatHistoryPage({ workspaceId }: { workspaceId: string }): React.JSX.Element {
  const { locale, t } = useI18n();
  const [kind, setKind] = useState<ChatKind>("all");
  const [searchInput, setSearchInput] = useState("");
  const [search, setSearch] = useState("");
  const [offset, setOffset] = useState(0);
  const [page, setPage] = useState<ChatInteractionPage>({ items: [], total: 0 });
  const [refresh, setRefresh] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<Error | null>(null);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setError(null);
    setPage({ items: [], total: 0 });
    dashboardApi.listConversations(workspaceId, kind, search, offset)
      .then((next) => { if (!cancelled) setPage(next); })
      .catch((reason: unknown) => { if (!cancelled) setError(reason instanceof ApiError ? reason : new Error()); })
      .finally(() => { if (!cancelled) setLoading(false); });
    return () => { cancelled = true; };
  }, [workspaceId, kind, search, offset, refresh]);

  return <div className="page-stack chat-history-page">
    <div className="page-heading">
      <h1>{t("app.agentSettings")}</h1>
      <button className="button button-secondary" type="button" onClick={() => setRefresh((value) => value + 1)} disabled={loading}>
        <RefreshCw size={15} />{t("overview.refresh")}
      </button>
    </div>
    <section className="panel chat-activity" aria-label={t("chat.title")}>
      <div className="panel-heading">
        <h2>{t("chat.title")}{!loading && !error && <span className="chat-count">{page.total.toLocaleString(locale)}</span>}</h2>
        <form className="chat-filters" onSubmit={(event) => { event.preventDefault(); setOffset(0); setSearch(searchInput.trim()); setRefresh((value) => value + 1); }}>
          <div className="chat-search">
            <button type="submit" aria-label={t("chat.search")}><Search size={16} aria-hidden="true" /></button>
            <input id="chat-search" type="search" aria-label={t("chat.search")} value={searchInput} maxLength={200} placeholder={t("chat.search")} onChange={(event) => {
              setSearchInput(event.target.value);
              if (!event.target.value && search) { setOffset(0); setSearch(""); }
            }} />
          </div>
          <label className="chat-kind">
            <ListFilter size={15} aria-hidden="true" />
            <select id="chat-kind" aria-label={t("chat.type")} value={kind} onChange={(event) => { setOffset(0); setKind(event.target.value as ChatKind); }}>
              <option value="all">{t("chat.all")}</option><option value="group">{t("chat.group")}</option><option value="direct">{t("chat.direct")}</option>
            </select>
            <ChevronDown size={14} aria-hidden="true" />
          </label>
        </form>
      </div>
      {error ? <p className="chat-empty" role="alert">{error instanceof ApiError ? error.message : t("app.dashboardRequestFailed")}</p>
        : loading ? <div className="loading-inline" role="status"><LoaderCircle size={18} className="spin" />{t("chat.loading")}</div>
          : page.items.length ? <table className="chat-activity-table" aria-label={t("chat.title")}>
            <thead><tr>
              <th scope="col" className="chat-time">{t("autoScan.started")}</th>
              <th scope="col" className="chat-person">{t("chat.user")}</th>
              <th scope="col">{t("chat.conversation")}</th>
              <th scope="col" className="chat-status">{t("autoScan.status")}</th>
              <th scope="col" className="chat-duration">{t("autoScan.duration")}</th>
              <th scope="col" className="chat-trace">Langfuse</th>
              <th className="chat-action" aria-label={t("chat.expand")} />
            </tr></thead>
            <tbody>{page.items.map((interaction) => <InteractionRow key={`${workspaceId}:${interaction.run_id}`} workspaceId={workspaceId} interaction={interaction} />)}</tbody>
          </table> : <div className="chat-empty"><MessageSquare size={22} /><p>{t("chat.empty")}</p></div>}
      {page.total > 20 && <div className="chat-pagination">
        <button className="button button-secondary" type="button" disabled={loading || offset === 0} onClick={() => setOffset((value) => value - 20)}>{t("autoScan.previous")}</button>
        <span className="muted">{Math.floor(offset / 20) + 1} / {Math.ceil(page.total / 20)}</span>
        <button className="button button-secondary" type="button" disabled={loading || offset + 20 >= page.total} onClick={() => setOffset((value) => value + 20)}>{t("autoScan.next")}</button>
      </div>}
    </section>
  </div>;
}

function InteractionRow({ workspaceId, interaction }: {
  workspaceId: string; interaction: ChatInteraction;
}): React.JSX.Element {
  const { locale, t } = useI18n();
  const id = useId();
  const [expanded, setExpanded] = useState(false);
  const [detail, setDetail] = useState<ChatInteractionDetail | null>(null);
  const [failed, setFailed] = useState(false);
  const [resend, setResend] = useState<"idle" | "sending" | "done" | "error">("idle");

  useEffect(() => {
    if (!expanded || detail) return;
    let cancelled = false;
    dashboardApi.getConversation(workspaceId, interaction.run_id)
      .then((next) => { if (!cancelled) setDetail(next); })
      .catch(() => { if (!cancelled) setFailed(true); });
    return () => { cancelled = true; };
  }, [expanded, detail, workspaceId, interaction.run_id]);

  const date = new Date(interaction.started_at);
  const valid = Number.isFinite(date.valueOf());
  const day = valid ? date.toLocaleDateString(locale, { dateStyle: "medium" }) : "";
  const time = valid ? date.toLocaleTimeString(locale, { hour: "2-digit", minute: "2-digit" }) : "—";
  const direct = ["p2p", "private", "dm"].includes(interaction.chat_type.toLowerCase());
  const source = direct ? t("chat.direct") : interaction.chat_name || t("chat.group");
  const user = interaction.sender_name || identifierLabel(interaction.sender_id);
  const traceUrl = interaction.trace_url ? safeLink(interaction.trace_url) : "";
  const toggle = expanded ? t("chat.collapse") : t("chat.expand");
  const reply = interaction.output_preview.trim().split(/\n\s*\n/, 1)[0];
  const delivery = resend === "error" ? "unknown" : detail?.reply_status ?? interaction.reply_status;
  const deliveryIssue = delivery === "failed" || delivery === "unknown";
  const deliveryLabels = { sent: t("chat.resent"), failed: t("chat.replyFailed"), unknown: t("chat.replyUnknown") };
  const deliveryMessage = () => {
    if (resend === "error") return t("chat.resendError");
    if (resend === "sending") return t("chat.resending");
    return deliveryLabels[delivery ?? "unknown"];
  };
  async function resendReply() {
    if (delivery !== "failed" || resend === "sending") return;
    setResend("sending");
    try {
      setDetail(await dashboardApi.resendReply(workspaceId, interaction.run_id));
      setResend("done");
    } catch {
      // The local HTTP request can fail after Feishu has accepted the reply.
      setResend("error");
    }
  }
  function toggleDetail() {
    setFailed(false);
    setExpanded((open) => !open);
  }
  return <>
    <tr className={expanded ? "chat-row is-open" : "chat-row"} onClick={(event) => {
      if (event.target instanceof Element && event.target.closest("a, button")) return;
      if (window.getSelection()?.isCollapsed === false) return;
      toggleDetail();
    }}>
      <td className="chat-time">
        <time dateTime={interaction.started_at}><span>{time}</span>{day && <span>{day}</span>}</time>
      </td>
      <td className="chat-person">
        <span className="chat-name" title={interaction.sender_id}>{user}</span>
        <span className="chat-source" title={source}>
          {direct ? <UserRound size={13} aria-hidden="true" /> : <UsersRound size={13} aria-hidden="true" />}
          <span>{source}</span>
        </span>
      </td>
      <td className="chat-preview">
        <span className="chat-question"><span className="sr-only">{t("chat.input")} </span>{inputSummary(interaction.input_preview) || "—"}</span>
        {reply && <span className="chat-reply">
          <CornerDownRight size={14} aria-hidden="true" />
          <span><span className="sr-only">{t("chat.output")} </span>
            <ReactMarkdown remarkPlugins={[remarkGfm]} skipHtml allowedElements={[]} unwrapDisallowed>{reply}</ReactMarkdown>
          </span>
        </span>}
      </td>
      <td className="chat-status"><div className="chat-outcomes">
        {(!deliveryIssue || interaction.status !== "succeeded") && <RunStatus status={interaction.status} />}
        {delivery === "failed" && <span className="status-pill status-danger">{t("chat.replyFailed")}</span>}
        {delivery === "unknown" && <span className="status-pill status-warning">{t("chat.replyUnknown")}</span>}
      </div></td>
      <td className="chat-duration">{interaction.duration_seconds === null ? "—" : formatSeconds(interaction.duration_seconds)}</td>
      <td className="chat-trace">{traceUrl ? <a className="chat-trace-link" href={traceUrl} target="_blank" rel="noopener noreferrer"
        title={t("chat.viewTrace")} aria-label={["Langfuse", t("chat.viewTrace"), user, day, time].join(" · ")}>
        <ExternalLink size={15} aria-hidden="true" /><span>{t("chat.viewTrace")}</span>
      </a> : "—"}</td>
      <td className="chat-action">
        <button className="chat-toggle" type="button" aria-expanded={expanded} aria-controls={expanded ? id : undefined}
          aria-label={[toggle, user, day, time].join(" · ")} onClick={toggleDetail}>
          {expanded ? <ChevronDown size={17} aria-hidden="true" /> : <ChevronRight size={17} aria-hidden="true" />}
        </button>
      </td>
    </tr>
    {expanded && <tr className="chat-detail" id={id}><td colSpan={7}>
      {failed ? <p role="alert">{t("chat.messageFailed")}</p>
        : !detail ? <p role="status"><LoaderCircle size={15} className="spin" aria-hidden="true" />{t("chat.messageLoading")}</p>
          : <dl>
            <dt>{t("chat.user")}</dt>
            <dd className="chat-identity">{interaction.sender_name} <span className="mono">{interaction.sender_id}</span>{!direct && interaction.chat_name && <span>{interaction.chat_name}</span>}</dd>
            <dt>{t("chat.input")}</dt>
            <dd className="chat-input"><MessageInput text={detail.input_text} /></dd>
            <dt>{t("chat.output")}</dt>
            <dd className="chat-output"><MessageMarkdown text={detail.output_text || "—"} /></dd>
            {(deliveryIssue || resend !== "idle") && <>
              <dt>{t("chat.execution")}</dt>
              <dd className="chat-delivery">
                <RunStatus status={interaction.status} />
                <span role="status">{deliveryMessage()}</span>
                {delivery === "failed" && <button className="button button-secondary" type="button"
                  onClick={resendReply} disabled={resend === "sending"}>
                  <Send size={14} aria-hidden="true" />{t("chat.resend")}
                </button>}
              </dd>
            </>}
          </dl>}
    </td></tr>}
  </>;
}

// Feishu escapes '<' inside its quoted text, so each block stops at the next tag.
const feishuContext = /<feishu-(quoted-message|shared-context)>([^<]*)<\/feishu-\1>/g;

// Older records can contain Feishu's context wrappers even in the truncated preview.
function inputSummary(text: string): string {
  const request = text.replace(feishuContext, "").trim();
  return (request || text).replace(/<\/?feishu-(?:quoted-message|shared-context)>/g, "").trim();
}

function MessageInput({ text }: { text: string }): React.JSX.Element {
  const blocks = [];
  let offset = 0;
  for (const match of text.matchAll(feishuContext)) {
    const message = text.slice(offset, match.index);
    if (message.trim()) blocks.push(message);
    blocks.push(<blockquote key={match.index}>{match[2].trim().replaceAll("&lt;", "<")}</blockquote>);
    offset = match.index + match[0].length;
  }
  return <>{blocks}{text.slice(offset).trimStart() || (!blocks.length && "—")}</>;
}

function MessageMarkdown({ text }: { text: string }): React.JSX.Element {
  return <ReactMarkdown remarkPlugins={[remarkGfm]} skipHtml disallowedElements={["img"]} urlTransform={safeLink} components={{ a: ({ children, href }) => href ? <a href={href} target="_blank" rel="noopener noreferrer">{children}</a> : <span>{children}</span> }}>{text}</ReactMarkdown>;
}

function identifierLabel(identifier: string): string {
  return identifier.length > 20 ? `${identifier.slice(0, 6)}…${identifier.slice(-4)}` : identifier;
}

function safeLink(url: string): string {
  try {
    const parsed = new URL(url);
    return ["https:", "http:"].includes(parsed.protocol) && !parsed.username && !parsed.password ? url : "";
  } catch {
    return "";
  }
}

function RunStatus({ status }: { status: string }): React.JSX.Element {
  const { t } = useI18n();
  const labels: Record<string, string> = {
    running: t("chat.running"), succeeded: t("chat.succeeded"), failed: t("chat.failed"),
    timed_out: t("chat.timedOut"), interrupted: t("chat.interrupted"), cancelled: t("chat.cancelled"),
  };
  const tone = status === "succeeded" ? "status-ready" : status === "running" ? "status-warning" : "status-danger";
  return <span className={`status-pill ${tone}`}>{labels[status] ?? status}</span>;
}
