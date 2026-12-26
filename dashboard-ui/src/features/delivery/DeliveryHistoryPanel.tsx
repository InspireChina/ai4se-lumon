import { Activity, ChevronDown, Clock3, History, LoaderCircle, Play, RefreshCw, Square, Trash2 } from "lucide-react";
import { WorkflowStage, type StageState } from "../../shared/WorkflowStage";
import { SectionTabs } from "../../shared/SectionTabs";
import { Fragment, useEffect, useRef, useState } from "react";
import { ApiError, dashboardApi } from "../../app/api";
import { stageDuration } from "../../shared/duration";
import { useI18n, type Translator } from "../../shared/i18n";
import type { DeliveryActivity, DeliveryHistory, DeliveryPoll, DeliveryRun } from "../../shared/types";
import { DeliveryRework, deliveryReworks } from "./DeliveryRework";
import { attemptStart, deliveryStage, deliveryTimings, stages } from "./deliveryTiming";

export function DeliveryHistoryPanel({ workspaceId, onError }: {
  workspaceId: string; onError: (message: string | null) => void;
}): React.JSX.Element {
  const { locale, t } = useI18n();
  const [tab, setTab] = useState<"runs" | "polls">("runs");
  const [history, setHistory] = useState<DeliveryHistory>({ runs: [], polls: [] });
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [refresh, setRefresh] = useState(0);
  const [loading, setLoading] = useState<"runs" | "polls" | null>("runs");
  const firstLoad = useRef(true);
  const [now, setNow] = useState(Date.now());
  const [deleting, setDeleting] = useState<string | null>(null);
  const [controlling, setControlling] = useState<string | null>(null);

  useEffect(() => {
    if (deleting !== null || controlling !== null) return;
    let cancelled = false;
    let timer: number | undefined;
    async function load(): Promise<void> {
      try {
        if (firstLoad.current) {
          const stories = await dashboardApi.getDeliveryHistory(workspaceId, "runs");
          if (cancelled) return;
          firstLoad.current = false;
          setHistory(stories);
          setNow(Date.now());
          setLoading("polls");
        }
        const next = await dashboardApi.getDeliveryHistory(workspaceId);
        if (cancelled) return;
        setHistory(next);
        setLoading(null);
        setNow(Date.now());
      } catch (reason: unknown) {
        if (!cancelled) onError(reason instanceof ApiError ? reason.message : t("app.dashboardRequestFailed"));
      } finally {
        if (!cancelled) {
          timer = window.setTimeout(() => void load(), 3000);
        }
      }
    }
    void load();
    return () => { cancelled = true; window.clearTimeout(timer); };
  }, [workspaceId, refresh, onError, t, deleting, controlling]);

  const current = latestDeliveryRun(history.runs);
  const inspected = selectedId && selectedId !== current?.run_id
    ? [...history.runs, ...history.polls].find((item) => item.run_id === selectedId)
    : undefined;
  const currentActivity = useDeliveryActivity(workspaceId, current, onError);
  const inspectedActivity = useDeliveryActivity(workspaceId, inspected, onError);
  const startedAt = current ? attemptStart(current, history.polls) : "";
  const reworks = deliveryReworks(currentActivity);
  const live = current !== undefined && isLive(current);
  const pollRunning = history.polls.some((poll) => poll.state === "running");
  const hasRunning = history.runs.some(isLive) || pollRunning;

  useEffect(() => {
    if (!hasRunning) return;
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [hasRunning]);

  function timeLabel(timestamp: string): string {
    return new Date(timestamp).toLocaleString(locale, {
      month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", year: "numeric",
    });
  }

  function inspection(item: DeliveryRun | DeliveryPoll, columns: number) {
    if (item.run_id !== selectedId) return null;
    return <tr className="inspection-row"><td colSpan={columns}>
      <DeliveryInspection run={item} activity={item === current ? currentActivity : inspectedActivity} timeLabel={timeLabel}
        onClose={() => setSelectedId(null)} />
    </td></tr>;
  }

  function inspectButton(item: DeliveryRun | DeliveryPoll, label: string) {
    const expanded = item.run_id === selectedId;
    return <button type="button" className="delivery-inspect" aria-expanded={expanded}
      aria-label={t("autoDelivery.inspect") + " " + label} onClick={() => setSelectedId(expanded ? null : item.run_id)}>
      <DeliveryStatus item={item} /><ChevronDown size={14} />
    </button>;
  }

  async function control(item: DeliveryRun, action: "resume" | "stop"): Promise<void> {
    if (controlling !== null || !window.confirm(t(`autoDelivery.${action}Confirm`, { key: item.story_key }))) return;
    setControlling(item.run_id);
    onError(null);
    try {
      await dashboardApi.controlDelivery(workspaceId, item.run_id, action, item.attempt ?? 1);
      setRefresh((value) => value + 1);
    } catch (reason: unknown) {
      onError(reason instanceof ApiError ? reason.message : t("app.dashboardRequestFailed"));
    } finally {
      setControlling(null);
    }
  }

  function controlButton(item: DeliveryRun): React.JSX.Element | null {
    const action = item.state === "running" ? "stop" : "resume";
    if (item.state === "completed" || item.recovery === "unconfirmed" || (action === "stop" && item.stopping == null)) return null;
    return <button className="button button-secondary" type="button" disabled={controlling !== null || deleting !== null || Boolean(item.stopping) || (action === "resume" && (loading !== null || hasRunning))} onClick={() => void control(item, action)}>
      {controlling === item.run_id || item.stopping ? <LoaderCircle size={14} className="spin" /> : action === "stop" ? <Square size={14} /> : <Play size={14} />}
      {t(item.stopping ? "autoDelivery.stopping" : `autoDelivery.${action}`)}
    </button>;
  }

  async function deleteHistory(item: DeliveryRun): Promise<void> {
    if (deleting !== null || !window.confirm(t("autoDelivery.deleteConfirm", { key: item.story_key }))) return;
    setDeleting(item.run_id);
    onError(null);
    try {
      await dashboardApi.deleteDeliveryHistory(workspaceId, item.run_id);
      setHistory((current) => ({ ...current, runs: current.runs.filter((run) => run.run_id !== item.run_id) }));
      if (selectedId === item.run_id) setSelectedId(null);
    } catch (reason: unknown) {
      onError(reason instanceof ApiError && reason.status !== 404 ? reason.message : t("autoDelivery.deleteFailed"));
    } finally {
      setDeleting(null);
    }
  }

  const runTable = <section className="panel run-table" aria-label={t("autoDelivery.history")}>
    <div className="table-scroll scan-history-scroll delivery-history-scroll" tabIndex={0} role="region" aria-label={t("autoDelivery.history")}>
      <table className="scan-history-table delivery-history-table">
        <thead><tr><th scope="col">{t("autoDelivery.story")}</th><th scope="col">{t("autoScan.started")}</th><th scope="col">{t("autoScan.status")}</th><th scope="col">{t("autoScan.duration")}</th><th scope="col">{t("autoDelivery.actions")}</th></tr></thead>
        <tbody>{history.runs.length ? history.runs.map((item) => <Fragment key={item.run_id}><tr>
          <td className="delivery-story-cell"><StoryLink run={item} className="delivery-story-line" showKey={false} /><small className="muted delivery-story-metadata">{item.story_key}</small></td>
          <td>{timeLabel(attemptStart(item, history.polls))}</td>
          <td>{inspectButton(item, item.story_key)}</td>
          <td>{duration(item, now, attemptStart(item, history.polls))}</td>
          <td><div className="panel-actions">{item.state !== "running" && controlButton(item)}<button className="button button-secondary delivery-history-delete" title={t("autoDelivery.delete")} type="button" aria-label={`${t("autoDelivery.delete")} ${item.story_key}`} disabled={loading !== null || deleting !== null || controlling !== null || item.state === "running" || pollRunning} onClick={() => void deleteHistory(item)}>
            {deleting === item.run_id ? <LoaderCircle size={14} className="spin" /> : <Trash2 size={15} />}<span className="sr-only">{t("autoDelivery.delete")}</span>
          </button></div></td>
        </tr>{inspection(item, 5)}</Fragment>) : <tr><td colSpan={5} className="empty-table">{t(loading === "runs" ? "autoDelivery.loading" : "autoDelivery.noHistory")}</td></tr>}</tbody>
      </table>
    </div>
  </section>;

  const pollTable = <section className="panel poll-table" aria-label={t("autoDelivery.schedulerActivity")}>
    <div className="table-scroll scan-history-scroll delivery-history-scroll" tabIndex={0} role="region" aria-label={t("autoDelivery.schedulerActivity")}>
      <table className="scan-history-table delivery-history-table">
        <thead><tr><th scope="col">{t("autoScan.started")}</th><th scope="col">{t("autoScan.status")}</th><th scope="col">{t("autoScan.duration")}</th></tr></thead>
        <tbody>{history.polls.length ? history.polls.map((item) => <Fragment key={item.run_id}><tr>
          <td>{timeLabel(item.started_at)}</td><td>{inspectButton(item, timeLabel(item.started_at))}</td>
          <td>{duration(item, now)}</td>
        </tr>{inspection(item, 3)}</Fragment>) : <tr><td colSpan={3} className="empty-table">{t(loading ? "autoDelivery.loading" : "autoDelivery.noActivity")}</td></tr>}</tbody>
      </table>
    </div>
  </section>;

  return <>
    <section className="panel delivery-progress-panel" aria-label={t("autoDelivery.progress")}>
      <div className="panel-heading">
        <h2>{t("autoDelivery.progress")}</h2>
        <div className="panel-actions">
          {current && controlButton(current)}
          <button className="button button-secondary" type="button" aria-label={t("overview.refresh")} onClick={() => setRefresh((value) => value + 1)}><RefreshCw size={15} />{t("overview.refresh")}</button>
        </div>
      </div>
      {loading === "runs" ? <div className="loading-inline" role="status"><LoaderCircle size={18} className="spin" />{t("autoDelivery.loading")}</div>
        : current ? <div className="delivery-progress-body">
          <div className="delivery-facts">
            <div><span>{t("autoDelivery.story")}</span><strong><StoryLink run={current} className="delivery-progress-story" /></strong></div>
            <div><span>{t("autoScan.status")}</span><DeliveryStatus item={current} /></div>
            <div><span>{t("autoScan.started")}</span><strong>{timeLabel(startedAt)}</strong></div>
            <div><span>{t("autoDelivery.attempt", { count: current.attempt ?? 1 })}</span><strong>{duration(current, now, startedAt)}</strong></div>
          </div>
          <DeliveryStages run={current} activity={currentActivity} startedAt={startedAt} now={now} />
          <DeliveryRework run={current} reworks={reworks} timeLabel={timeLabel} />
          <DeliveryActivityDetails activity={currentActivity} live={live} timeLabel={timeLabel} />
        </div> : <p className="delivery-empty">{t("autoDelivery.noProgress")}</p>}
    </section>

    <SectionTabs<"runs" | "polls"> label={t("autoDelivery.title")} selected={tab} onChange={setTab} items={[
      { id: "runs", label: t("autoDelivery.history"), count: history.runs.length, icon: History, content: runTable },
      { id: "polls", label: t("autoDelivery.schedulerActivity"), count: history.polls.length, icon: Activity, content: pollTable },
    ]} />
  </>;
}

function DeliveryStages({ run, activity, startedAt, now }: {
  run: DeliveryRun; activity: DeliveryActivity[]; startedAt: string; now: number;
}): React.JSX.Element {
  const { t } = useI18n();
  const timings = deliveryTimings(run, activity, startedAt);
  const phase = deliveryStage(run.phase) ?? timings.at(-1)?.stage;
  const currentIndex = stages.findIndex(stage => stage === phase);
  const first = timings[0];
  // A truncated log cannot prove that the earlier stages were skipped.
  const resumed = (run.attempt ?? 1) > 1 && first && Date.parse(first.started_at) === Date.parse(startedAt);
  const resumeIndex = resumed ? stages.indexOf(first.stage) : -1;

  return <ol className="delivery-stages" aria-label={t("autoDelivery.stages")}>
    {stages.map((stage, index) => {
      const visits = timings.filter(entry => entry.stage === stage);
      const active = index === currentIndex && run.state !== "completed";
      let state: StageState = "pending";
      if (!active && index < resumeIndex && !visits.length) state = "skipped";
      else if (run.state === "completed" || index < currentIndex) state = "complete";
      else if (active) state = run.recovery === "unconfirmed" ? "unknown" : run.state;
      else if (visits.length) state = "returned";
      const missing = state === "skipped" ? "—" : t("autoScan.stage.notRecorded");
      const elapsed = state === "pending" ? undefined : stageDuration(visits, state === "running" ? now : undefined, missing);
      return <WorkflowStage key={stage} label={t(`autoDelivery.stage.${stage}`)} current={active} state={state} duration={elapsed} />;
    })}
  </ol>;
}

function useDeliveryActivity(
  workspaceId: string, item: DeliveryRun | DeliveryPoll | undefined, onError: (message: string | null) => void,
): DeliveryActivity[] {
  const { t } = useI18n();
  const [activity, setActivity] = useState<{ id: string; events: DeliveryActivity[] } | null>(null);
  useEffect(() => {
    if (!item) return;
    let cancelled = false;
    const id = item.run_id;
    void dashboardApi.getDeliveryActivity(workspaceId, id).then((events) => {
      if (!cancelled) setActivity({ id, events: events.sort((a, b) => Date.parse(a.at) - Date.parse(b.at)).slice(-200) });
    }).catch((reason: unknown) => {
      if (!cancelled) onError(reason instanceof ApiError ? reason.message : t("app.dashboardRequestFailed"));
    });
    return () => { cancelled = true; };
  }, [workspaceId, item, onError, t]);
  return activity && activity.id === item?.run_id ? activity.events : [];
}

function isLive(item: DeliveryRun | DeliveryPoll): boolean {
  return item.state === "running" && !("recovery" in item && item.recovery === "unconfirmed");
}

function latestDeliveryRun(runs: DeliveryRun[]): DeliveryRun | undefined {
  const latest = [...runs].sort((a, b) => Date.parse(b.attempt_started_at ?? b.started_at) - Date.parse(a.attempt_started_at ?? a.started_at));
  return latest.find(isLive) ?? latest[0];
}

function DeliveryInspection({ run, activity, timeLabel, onClose }: {
  run: DeliveryRun | DeliveryPoll; activity: DeliveryActivity[];
  timeLabel: (timestamp: string) => string; onClose: () => void;
}): React.JSX.Element {
  const { t } = useI18n();
  return <div className="delivery-inspection">
    <div className="panel-heading">
      <strong>{"story_key" in run ? <StoryLink run={run} className="delivery-progress-story" /> : timeLabel(run.started_at)}</strong>
      <button className="button button-secondary" type="button" onClick={onClose}>{t("app.close")}</button>
    </div>
    <div className="delivery-progress-body">
      {"story_key" in run && <DeliveryRework run={run} reworks={deliveryReworks(activity)} timeLabel={timeLabel} />}
      <DeliveryActivityList activity={activity} timeLabel={timeLabel} />
    </div>
  </div>;
}

function DeliveryActivityDetails({ activity, live, timeLabel }: {
  activity: DeliveryActivity[]; live: boolean; timeLabel: (timestamp: string) => string;
}): React.JSX.Element {
  const { t } = useI18n();
  return <details className="delivery-activity-details">
    <summary>{t("autoDelivery.activity")}{live && <span className="status-pill status-live"><Clock3 size={11} />{t("autoDelivery.live")}</span>}</summary>
    <DeliveryActivityList activity={activity} timeLabel={timeLabel} />
  </details>;
}

function DeliveryActivityList({ activity, timeLabel }: {
  activity: DeliveryActivity[]; timeLabel: (timestamp: string) => string;
}): React.JSX.Element {
  const { t } = useI18n();
  return <ol className="delivery-activity-list" aria-label={t("autoDelivery.activity")}>
    {activity.length ? activity.map((event, index) => <li key={`${event.at}-${index}`}>
      <time dateTime={event.at}>{timeLabel(event.at)}</time><span>{stageLabel(event.phase, t)}</span>
      <div className="delivery-event-content">
        <p>{event.detail}</p>
        {event.command ? <details className="delivery-command-details">
          <summary>{t("autoDelivery.commandDetails")}</summary>
          <pre><code>{event.command}</code></pre>
          <dl>
            {event.operation_id && <><dt>{t("autoDelivery.operationId")}</dt><dd>{event.operation_id}</dd></>}
            {event.exit_code != null && <><dt>{t("autoDelivery.exitCode")}</dt><dd>{event.exit_code}</dd></>}
          </dl>
          <small className="muted">{t("autoDelivery.commandPrivacy")}</small>
        </details> : event.detail.startsWith("command execution:") && <small className="muted">{t("autoDelivery.commandUnavailable")}</small>}
      </div>
    </li>) : <li className="muted">{t("autoDelivery.noActivity")}</li>}
  </ol>;
}

function StoryLink({ run, className, showKey = true }: {
  run: DeliveryRun; className: string; showKey?: boolean;
}): React.JSX.Element {
  const label = showKey ? `[${run.story_key}] ${run.story_title}` : run.story_title;
  const content = showKey ? <><span className="delivery-story-key">[{run.story_key}]</span> {run.story_title}</> : run.story_title;
  return run.jira_url ? <a className={className} title={label} href={run.jira_url} target="_blank" rel="noreferrer">{content}</a> : <span className={className} title={label}>{content}</span>;
}

function DeliveryStatus({ item }: { item: DeliveryRun | DeliveryPoll }): React.JSX.Element {
  const { t } = useI18n();
  const state = "story_key" in item ? item.recovery ?? item.state : item.state;
  const tones = { completed: "ready", failed: "danger", running: "live", idle: "neutral", stopped: "neutral", blocked: "warning", interrupted: "warning", unconfirmed: "warning" };
  const tone = tones[state];
  return <span className={`status-pill status-${tone}`}>{t(`autoDelivery.status.${state}`)}</span>;
}

function stageLabel(phase: string, t: Translator): string {
  const stage = deliveryStage(phase);
  return stage ? t(`autoDelivery.stage.${stage}`) : phase;
}

function duration(run: DeliveryRun | DeliveryPoll, now: number, startedAt = run.started_at): string {
  let seconds = run.duration_seconds;
  if (isLive(run)) seconds = Math.max(0, Math.floor((now - Date.parse(startedAt)) / 1000));
  else if (run.finished_at && Date.parse(startedAt) < Date.parse(run.started_at)) {
    seconds = Math.floor((Date.parse(run.finished_at) - Date.parse(startedAt)) / 1000);
  }
  return seconds === null ? "—" : `${Math.floor(seconds / 60)}m${seconds % 60}s`;
}
