import {
  ArrowLeft, ArrowUpRight, Check, ChevronDown, ChevronRight, CircleAlert, Clock3, Download, FileSpreadsheet,
  FlaskConical, Hash, History, Image, ListFilter, LoaderCircle, Play, RotateCw, Settings, Square, Stethoscope,
  RotateCcw, Terminal, Timer, Video, Workflow, X,
} from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, dashboardApi } from "../../app/api";
import { useI18n } from "../../shared/i18n";
import { describeSchedule } from "../../shared/schedule";
import type { AutoTestCaseDetail, AutoTestHistory, AutoTestPreflight, AutoTestRun, AutoTestRunDetail, AutoTestSettings } from "../../shared/types";
import { testTargetLabel } from "../settings/platformLabels";
import { AutoTestWorkflowDialog } from "./AutoTestWorkflowDialog";
import { EvidencePreview, type EvidenceFile } from "./EvidencePreview";
import "./autoTest.css";

type Props = {
  workspaceId: string;
  onSettings: () => void;
  onError: (error: string | null) => void;
};

const messages = {
  en: {
    run: "Run now", runs: "Test runs", settings: "Settings", workflow: "Workflow",
    issue: "Jira issue", status: "Status", results: "Results", started: "Started",
    stop: "Stop", stopping: "Stopping", retry: "Retest", publish: "Retry Jira publication",
    reset: "Reset", resetDone: "{key} reset. Select Run pilot to start fresh.",
    confirmReset: "Reset {key}? All local runs and evidence for this card will be archived. Jira will stay unchanged. This won’t start a test.",
    files: "Evidence", noRuns: "No test runs yet", next: "Run a test to see its results here.",
    configure: "Set the Jira site and project in Settings → Jira, then add a trigger query in Auto Test settings.", waiting: "Checking Jira…",
    loading: "Loading tests…", workbook: "Excel test cases", recording: "Recording",
    screenshot: "Screenshot", download: "Download", previewLoading: "Loading preview…",
    previewFailed: "Preview unavailable. Try downloading the file.",
    running: "Running", completed: "Completed", blocked: "Blocked",
    stopped: "Stopped", interrupted: "Interrupted", planning: "Planning cases", preparing: "Preparing data", building: "Building",
    testing: "Testing", passed: "Passed", failed: "Failed", review: "Review",
    not_run: "Not run", pending: "Pending", published: "Published", partial: "Partially published",
    preflight: "Preflight", claiming: "Claiming Jira card", gaps: "Coverage gaps", cases: "Test cases", provenance: "Provenance",
    preconditions: "Preconditions", testData: "Test data", expected: "Expected", observed: "Observed",
    idle: "No eligible Jira issues.", publication: "Jira publication",
    progress: "Run progress", noActive: "No test running", attempts: "Run history", runCount: "{count} runs",
    latest: "Latest run", elapsed: "Elapsed", finished: "Finished", duration: "Duration", criteria: "Acceptance criteria",
    checkEnvironment: "Check environment", checkingEnvironment: "Checking environment…",
    ready: "Ready", skipped: "Skipped", restricted: "Restricted", missing: "Missing",
    all: "All statuses", noMatch: "No matching test runs", scheduleOff: "Schedule off",
    pilot: "Run pilot", pilotIssue: "Pilot Jira issue", step: "Step",
    blockedOrigins: "Blocked origins", log: "Run log", logLoading: "Loading log…", logFailed: "The run log is unavailable.",
  },
  "zh-TW": {
    run: "立即執行", runs: "測試記錄", settings: "設定", workflow: "流程",
    issue: "Jira 卡片", status: "狀態", results: "結果", started: "開始時間",
    stop: "停止", stopping: "正在停止", retry: "重測", publish: "重試 Jira 發佈",
    reset: "重設", resetDone: "已重設 {key}。選擇「試跑指定卡片」即可從頭開始。",
    confirmReset: "重設 {key}？這張卡片的所有本機測試記錄和證據將移入封存區。Jira 保持不變，也不會立即啟動測試。",
    files: "測試證據", noRuns: "目前沒有測試記錄", next: "執行測試後，結果會顯示在這裡。",
    configure: "請在「設定 → Jira」填寫站點和專案代碼，再到「自動測試」填寫觸發條件", waiting: "正在查詢 Jira…",
    loading: "正在載入測試…", workbook: "Excel 用例", recording: "錄屏",
    screenshot: "截圖", download: "下載", previewLoading: "正在載入預覽…",
    previewFailed: "無法載入預覽。請下載檔案後查看。",
    running: "執行中", completed: "已完成", blocked: "阻塞",
    stopped: "已停止", interrupted: "已中斷", planning: "生成用例", preparing: "準備測試資料", building: "構建中",
    testing: "測試中", passed: "通過", failed: "失敗", review: "待複核",
    not_run: "未執行", pending: "待發佈", published: "已發佈", partial: "部分發佈",
    preflight: "環境預檢", claiming: "認領 Jira 卡片", gaps: "覆蓋缺口", cases: "測試用例", provenance: "來源",
    preconditions: "前置條件", testData: "測試資料", expected: "預期結果", observed: "實際結果",
    idle: "沒有符合條件的 Jira 卡片。", publication: "Jira 發佈",
    progress: "執行進度", noActive: "目前沒有執行中的測試", attempts: "執行記錄", runCount: "{count} 次執行",
    latest: "最近執行", elapsed: "已用時間", finished: "結束時間", duration: "執行時間", criteria: "驗收標準",
    checkEnvironment: "環境體檢", checkingEnvironment: "正在檢查環境…",
    ready: "就緒", skipped: "略過", restricted: "受限", missing: "未設定",
    all: "全部狀態", noMatch: "沒有符合此狀態的測試記錄", scheduleOff: "排程已關閉",
    pilot: "試跑指定卡片", pilotIssue: "試跑卡片編號", step: "步驟",
    blockedOrigins: "已攔截的來源", log: "執行日誌", logLoading: "正在載入日誌…", logFailed: "無法讀取執行日誌",
  },
  "zh-CN": {
    run: "立即执行", runs: "测试记录", settings: "配置", workflow: "流程",
    issue: "Jira 卡片", status: "状态", results: "结果", started: "开始时间",
    stop: "停止", stopping: "正在停止", retry: "重测", publish: "重试 Jira 发布",
    reset: "重置", resetDone: "已重置 {key}。选择「试跑指定卡片」即可从头开始。",
    confirmReset: "重置 {key}？这张卡片的所有本地测试记录和证据将移入归档区。Jira 保持不变，也不会立即启动测试。",
    files: "测试证据", noRuns: "暂无测试记录", next: "执行测试后，结果会显示在这里。",
    configure: "请在「配置 → Jira」填写站点和项目键，再到「自动测试」填写触发条件", waiting: "正在查询 Jira…",
    loading: "正在加载测试…", workbook: "Excel 用例", recording: "录屏",
    screenshot: "截图", download: "下载", previewLoading: "正在加载预览…",
    previewFailed: "无法加载预览。请下载文件后查看。",
    running: "执行中", completed: "已完成", blocked: "阻塞",
    stopped: "已停止", interrupted: "已中断", planning: "生成用例", preparing: "准备测试数据", building: "构建中",
    testing: "测试中", passed: "通过", failed: "失败", review: "待复核",
    not_run: "未执行", pending: "待发布", published: "已发布", partial: "部分发布",
    preflight: "环境预检", claiming: "认领 Jira 卡片", gaps: "覆盖缺口", cases: "测试用例", provenance: "来源",
    preconditions: "前置条件", testData: "测试数据", expected: "预期结果", observed: "实际结果",
    idle: "没有符合条件的 Jira 卡片。", publication: "Jira 发布",
    progress: "执行进度", noActive: "当前没有执行中的测试", attempts: "执行记录", runCount: "{count} 次执行",
    latest: "最近执行", elapsed: "已用时间", finished: "结束时间", duration: "执行时间", criteria: "验收标准",
    checkEnvironment: "环境体检", checkingEnvironment: "正在检查环境…",
    ready: "就绪", skipped: "跳过", restricted: "受限", missing: "未设置",
    all: "全部状态", noMatch: "没有符合此状态的测试记录", scheduleOff: "计划已关闭",
    pilot: "试跑指定卡片", pilotIssue: "试跑卡片编号", step: "步骤",
    blockedOrigins: "已拦截的来源", log: "执行日志", logLoading: "正在加载日志…", logFailed: "无法读取执行日志",
  },
};
type Copy = (typeof messages)[keyof typeof messages];

const runStatuses = ["running", "completed", "blocked", "stopped", "interrupted"] as const;
const outcomes = ["passed", "failed", "review", "blocked", "not_run"] as const;
const stages = ["preflight", "claiming", "planning", "preparing", "building", "testing"] as const;

function issueRowId(run: AutoTestRun): string {
  return `auto-test-open-${run.jira_site.toLowerCase()}-${run.issue_key}`;
}

function runDuration(run: AutoTestRun, now: number): string {
  const end = run.status === "running" ? now : Date.parse(run.finished_at ?? "");
  const seconds = Math.max(0, Math.floor((end - Date.parse(run.started_at)) / 1000));
  if (!Number.isFinite(seconds)) return "—";
  return seconds < 60 ? `${seconds}s` : `${Math.floor(seconds / 60)}m ${seconds % 60}s`;
}

function RunStatus({ run, copy }: { run: AutoTestRun; copy: Copy }): React.JSX.Element {
  const style = run.status === "completed" ? "ready"
    : run.status === "blocked" ? "warning" : run.status === "running" ? "running" : "neutral";
  return <span className={`status-pill status-${style}`}>
    <span className={`auto-test-dot is-${run.status}`} aria-hidden="true" />
    {run.status === "running" && run.stopping ? copy.stopping : copy[run.status]}
  </span>;
}

function phaseLabel(run: AutoTestRun, copy: Copy): string {
  if (run.status !== "running") return "";
  const phase = stages.find((stage) => stage === run.phase);
  return phase ? copy[phase] : "";
}

export function AutoTestPage({ workspaceId, onSettings, onError }: Props): React.JSX.Element {
  const { locale, t } = useI18n();
  const copy = messages[locale];
  const [history, setHistory] = useState<AutoTestHistory>();
  const [selection, setSelection] = useState<{ issue: AutoTestRun; run: AutoTestRun }>();
  const [workflowOpen, setWorkflowOpen] = useState(false);
  const returnTo = useRef<{ origin: string; row: string } | undefined>(undefined);
  const [settings, setSettings] = useState<AutoTestSettings>();
  const [pending, setPending] = useState(false);
  const [pilotIssue, setPilotIssue] = useState("");
  const [resetKey, setResetKey] = useState("");
  const [statusFilter, setStatusFilter] = useState("");
  const preflightButton = useRef<HTMLButtonElement>(null);
  const [preflight, setPreflight] = useState<AutoTestPreflight>();
  const [preflightPending, setPreflightPending] = useState(false);
  const [now, setNow] = useState(Date.now);
  const issueRunId = selection?.issue.run_id;
  const reportError = useCallback((error: unknown) => {
    onError(error instanceof ApiError ? error.message : t("app.dashboardRequestFailed"));
  }, [onError, t]);

  useEffect(() => {
    let current = true;
    void dashboardApi.autoTestSettings(workspaceId).then((settings) => {
      if (current) setSettings(settings);
    }).catch((error: unknown) => { if (current) reportError(error); });
    return () => { current = false; };
  }, [workspaceId, reportError]);

  useEffect(() => {
    let current = true;
    let refreshing = false;
    async function refresh(): Promise<void> {
      if (refreshing) return;
      refreshing = true;
      try {
        const next = await dashboardApi.autoTestHistory(workspaceId, issueRunId);
        if (current) setHistory(next);
      } catch (error: unknown) {
        if (current) reportError(error);
      } finally {
        refreshing = false;
      }
    }
    void refresh();
    const timer = window.setInterval(() => void refresh(), 2500);
    return () => { current = false; window.clearInterval(timer); };
  }, [workspaceId, issueRunId, reportError]);

  async function perform(request: () => Promise<unknown>): Promise<boolean> {
    setPending(true);
    onError(null);
    try {
      await request();
      setHistory(await dashboardApi.autoTestHistory(workspaceId, issueRunId));
      return true;
    } catch (error: unknown) {
      reportError(error);
      return false;
    } finally {
      setPending(false);
    }
  }

  async function checkEnvironment(): Promise<void> {
    setPreflight(undefined);
    setPreflightPending(true);
    onError(null);
    try {
      setPreflight(await dashboardApi.autoTestPreflight(workspaceId));
    } catch (error: unknown) {
      reportError(error);
    } finally {
      setPreflightPending(false);
    }
  }

  const jiraConfigured = Boolean(settings?.jira_site && settings.jira_project);
  const configured = settings && jiraConfigured && Boolean(settings.trigger_jql);
  const pilotKey = pilotIssue.trim().toUpperCase();
  const validPilot = /^[A-Z][A-Z0-9_]*-[1-9][0-9]*$/.test(pilotKey)
    && pilotKey.split("-")[0] === settings?.jira_project;
  const runs = history?.runs ?? [];
  const active = history?.active_run ?? undefined;
  const hasRunning = Boolean(active);
  const attempts = selection ? (history?.attempts ?? []).filter((run) => issueRowId(run) === issueRowId(selection.issue)) : [];
  const selected = selection && (
    (active?.run_id === selection.run.run_id ? active : undefined)
    ?? runs.find((run) => run.run_id === selection.run.run_id)
    ?? attempts.find((run) => run.run_id === selection.run.run_id)
    ?? selection.run
  );
  const busy = Boolean(history?.starting || hasRunning);
  const status = history?.poll;
  const checking = Boolean(history?.starting && !hasRunning);
  const schedule = settings?.enabled
    ? describeSchedule(settings.schedule_expression, t) ?? (settings.schedule_expression || t("settings.enabled"))
    : copy.scheduleOff;
  const idleMessage = status?.status === "idle" ? copy.idle : copy.noActive;
  const date = new Intl.DateTimeFormat(locale, { dateStyle: "medium", timeStyle: "short" });

  useEffect(() => {
    if (issueRunId) {
      document.getElementById("auto-test-run-title")?.focus();
    } else if (returnTo.current) {
      const { origin, row } = returnTo.current;
      (document.getElementById(origin) ?? document.getElementById(row) ?? document.getElementById("auto-test-filter"))?.focus();
    }
  }, [issueRunId]);

  useEffect(() => {
    if (!hasRunning) return;
    setNow(Date.now());
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [hasRunning]);

  function openIssue(run: AutoTestRun, origin = issueRowId(run)): void {
    returnTo.current = { origin, row: issueRowId(run) };
    setSelection({ issue: run, run });
  }

  function stop(run: AutoTestRun): void {
    void perform(() => dashboardApi.stopAutoTest(workspaceId, run.run_id));
  }

  async function resetCard(run: AutoTestRun): Promise<void> {
    if (pending || busy || !window.confirm(copy.confirmReset.replace("{key}", run.issue_key))) return;
    const ids = attempts.length ? attempts.map(item => item.run_id) : [run.run_id];
    setPending(true);
    onError(null);
    try {
      await dashboardApi.resetAutoTestCard(workspaceId, run.run_id, ids);
      returnTo.current = { origin: "auto-test-pilot-key", row: "auto-test-filter" };
      setStatusFilter("");
      setPilotIssue(run.issue_key);
      setResetKey(run.issue_key);
      setHistory(undefined);
      setSelection(undefined);
    } catch (error: unknown) {
      reportError(error);
    } finally {
      setPending(false);
    }
  }

  if (selected) {
    const canReset = settings?.jira_site === selected.jira_site && settings.jira_project === selected.issue_key.split("-")[0]
      && (attempts.length > 0 || selection?.issue.attempt_count === 1);
    return <div className="auto-test">
      <IssueDetail run={selected} attempts={attempts} workspaceId={workspaceId} copy={copy} date={date} now={now}
        pending={pending} busy={busy} perform={perform} onSettings={onSettings} onBack={() => setSelection(undefined)} onStop={() => stop(selected)}
        onReset={canReset ? () => void resetCard(selected) : undefined}
        onSelect={(run) => setSelection((current) => current && { ...current, run })}
        onRetest={async () => {
          if (await perform(() => dashboardApi.startAutoTest(workspaceId, selected.run_id))) {
            setSelection((current) => current?.run.run_id === selected.run_id ? undefined : current);
          }
        }} />
    </div>;
  }

  const visibleRuns = statusFilter ? runs.filter(run => run.status === statusFilter) : runs;
  const emptyHeading = runs.length ? copy.noMatch : copy.noRuns;
  const canPilot = validPilot && jiraConfigured && history && !pending && !busy;
  return (
    <div className="page-stack auto-test">
      <div className="page-heading auto-test-heading">
        <div>
          <h1>{t("app.autoTest")}</h1>
          {settings && <div className="auto-test-schedule">
            <Clock3 size={14} aria-hidden="true" />
            <span>{schedule}</span>
            {history && !active && (checking || !status?.detail) && <span role="status">{checking ? copy.waiting : idleMessage}</span>}
          </div>}
        </div>
        <div className="auto-test-toolbar">
          <button className="button button-secondary" type="button" onClick={onSettings}>
            <Settings size={15} aria-hidden="true" />{copy.settings}
          </button>
          <button className="button button-secondary" type="button" onClick={() => setWorkflowOpen(true)}>
            <Workflow size={15} aria-hidden="true" />{copy.workflow}
          </button>
          <button ref={preflightButton} className="button button-secondary" type="button" disabled={preflightPending}
            aria-busy={preflightPending} aria-label={preflightPending ? copy.checkingEnvironment : undefined}
            onClick={() => void checkEnvironment()}>
            {preflightPending ? <LoaderCircle size={15} className="spin" aria-hidden="true" />
              : <Stethoscope size={15} aria-hidden="true" />}
            {copy.checkEnvironment}
          </button>
          <button className="button button-primary" type="button" disabled={pending || busy || !configured || !history}
            onClick={() => void perform(() => dashboardApi.startAutoTest(workspaceId))}>
            {checking ? <LoaderCircle size={15} className="spin" aria-hidden="true" /> : <Play size={15} aria-hidden="true" />}
            {copy.run}
          </button>
        </div>
      </div>
      {!busy && status?.detail && <p className="auto-test-poll" role="status">{status.detail}</p>}
      {resetKey && !busy && !runs.some(run => run.issue_key === resetKey && run.jira_site === settings?.jira_site) &&
        <p className="auto-test-reset-done" role="status"><Check size={15} aria-hidden="true" />{copy.resetDone.replace("{key}", resetKey)}</p>}
      {preflight && <section className="panel auto-test-diagnostics" aria-label={copy.checkEnvironment} aria-live="polite">
        <div className="panel-heading">
          <h2>{copy.checkEnvironment}</h2>
          <button type="button" className="auto-test-file-action" aria-label={t("app.close")} onClick={() => {
            setPreflight(undefined);
            preflightButton.current?.focus();
          }}><X size={17} aria-hidden="true" /></button>
        </div>
        <ul className="auto-test-checks">
          {preflight.checks.map(check => <li key={check.name}>
            <strong>{check.name}</strong>
            <span className={`status-pill status-${check.status === "ready" ? "ready" : check.status === "blocked" ? "warning" : "neutral"}`}>
              {copy[check.status]}
            </span>
            <p>{check.detail}</p>
          </li>)}
          {Object.entries(preflight.qa_variables).map(([name, present]) => <li key={name}>
            <code>{name}</code><span className={`status-pill ${present ? "status-ready" : "status-neutral"}`}>{present ? copy.ready : copy.missing}</span>
          </li>)}
        </ul>
      </section>}
      {active && <RunningProgress run={active} pending={pending} copy={copy} date={date} now={now}
        onOpen={(run) => openIssue(run, "auto-test-running-open")} onStop={stop} />}
      <section className="panel auto-test-runs" aria-labelledby="auto-test-runs-title">
        <div className="panel-heading">
          <div className="auto-test-list-heading">
            <h2 id="auto-test-runs-title">{copy.runs}</h2>
            {runs.length > 0 && <label className="auto-test-filter">
              <ListFilter size={14} aria-hidden="true" />
              <select id="auto-test-filter" value={statusFilter} aria-label={copy.status}
                onChange={event => setStatusFilter(event.target.value)}>
                <option value="">{copy.all}</option>
                {runStatuses.map(status => <option key={status} value={status}>{copy[status]}</option>)}
              </select>
              <ChevronDown size={13} aria-hidden="true" />
            </label>}
          </div>
          <form className="auto-test-pilot" onSubmit={(event) => {
            event.preventDefault();
            if (!canPilot) return;
            setResetKey("");
            void perform(() => dashboardApi.startAutoTest(workspaceId, undefined, pilotKey));
          }}>
            <label>
              <Hash size={14} aria-hidden="true" />
              <input id="auto-test-pilot-key" className="text-input" value={pilotIssue} maxLength={80} aria-label={copy.pilotIssue}
                placeholder={settings?.jira_project ? `${settings.jira_project}-123` : "QA-123"}
                spellCheck={false} autoComplete="off" onChange={(event) => { setResetKey(""); setPilotIssue(event.target.value); }} />
            </label>
            <button type="submit" className="button button-secondary"
              disabled={!canPilot}>{copy.pilot}</button>
          </form>
        </div>
        {visibleRuns.length ? (
          <RunTable runs={visibleRuns} allRuns={runs} copy={copy} date={date} now={now} onOpen={openIssue} />
        ) : (
          <div className="auto-test-empty" role="status">
            <span className="auto-test-empty-icon"><FlaskConical size={22} aria-hidden="true" /></span>
            <h3>{history ? emptyHeading : copy.loading}</h3>
            {history && !runs.length && <p>{configured === false ? copy.configure : copy.next}</p>}
          </div>
        )}
      </section>
      {workflowOpen && <AutoTestWorkflowDialog workspaceId={workspaceId} onClose={() => setWorkflowOpen(false)} />}
    </div>
  );
}

function RunningProgress({ run, pending, copy, date, now, onOpen, onStop }: {
  run: AutoTestRun; pending: boolean; copy: Copy;
  date: Intl.DateTimeFormat; now: number; onOpen: (run: AutoTestRun) => void; onStop: (run: AutoTestRun) => void;
}): React.JSX.Element {
  const stageIndex = stages.findIndex((stage) => stage === run.phase);
  return <section className="panel delivery-progress-panel auto-test-running" aria-labelledby="auto-test-running-title">
    <div className="panel-heading">
      <h2 id="auto-test-running-title">{copy.running}</h2>
      <button className="button button-secondary" type="button" disabled={pending || run.stopping} onClick={() => onStop(run)}>
        {run.stopping ? <LoaderCircle size={14} className="spin" aria-hidden="true" /> : <Square size={14} aria-hidden="true" />}
        {run.stopping ? copy.stopping : copy.stop}
      </button>
    </div>
    <div className="delivery-progress-body">
      <div className="delivery-facts auto-test-running-facts">
        <div><span>{copy.issue}</span>
          <button id="auto-test-running-open" className="auto-test-running-open" type="button" onClick={() => onOpen(run)}>
            <span className="auto-test-issue-key">{run.issue_key}</span> <strong>{run.issue_title}</strong>
          </button>
        </div>
        <div><span>{copy.started}</span><time dateTime={run.started_at}>{date.format(new Date(run.started_at))}</time></div>
        <div><span>{copy.elapsed}</span><strong>{runDuration(run, now)}</strong></div>
      </div>
      <ol className="delivery-stages auto-test-stages" aria-label={copy.progress}>
        {stages.map((stage, index) => {
          const current = index === stageIndex;
          const complete = index < stageIndex;
          return <li key={stage} className={complete ? "is-complete" : current ? `is-active${run.stopping ? "" : " is-running"}` : undefined}
            aria-current={current ? "step" : undefined}>
            <span className="delivery-stage-marker" aria-hidden="true">
              {complete ? <Check size={13} /> : current && !run.stopping ? <LoaderCircle size={13} className="spin" /> : <span className="auto-test-stage-dot" />}
            </span>
            <span>{copy[stage]}</span>
          </li>;
        })}
      </ol>
    </div>
  </section>;
}

function RunResults({ run, copy }: { run: AutoTestRun; copy: Copy }): React.JSX.Element {
  const results = outcomes.filter((name) => run.counts[name]);
  return results.length ? <ul className="auto-test-result-summary">
    {results.map((name) => <li key={name} className={`is-${name}`}><strong>{run.counts[name]}</strong> {copy[name]}</li>)}
  </ul> : <span>—</span>;
}

function RunTable({ runs, allRuns, copy, date, now, onOpen }: {
  runs: AutoTestRun[]; allRuns: AutoTestRun[]; now: number; copy: Copy; date: Intl.DateTimeFormat; onOpen: (run: AutoTestRun) => void;
}): React.JSX.Element {
  return (
    <table className="auto-test-history" aria-label={copy.runs}>
      <thead>
        <tr>
          <th scope="col">{copy.issue}</th>
          <th scope="col">{copy.status}</th>
          <th scope="col" className="auto-test-table-results">{copy.results}</th>
          <th scope="col" className="auto-test-table-date">{copy.latest}</th>
          <th scope="col" className="auto-test-table-duration">{copy.duration}</th>
        </tr>
      </thead>
      <tbody>
        {runs.map((run) => {
          const phase = phaseLabel(run, copy);
          const showSite = allRuns.some((other) => other !== run && other.issue_key === run.issue_key);
          return <tr key={issueRowId(run)}>
            <th scope="row">
              <button id={issueRowId(run)} type="button" className="auto-test-open" onClick={() => onOpen(run)}>
                <span className="auto-test-open-name">
                  <span className="auto-test-issue-meta">
                    <span className="auto-test-issue-key">{run.issue_key}</span>
                    {showSite && <span>{run.jira_site}</span>}
                    {run.attempt_count > 1 && <span>{copy.runCount.replace("{count}", String(run.attempt_count))}</span>}
                  </span>
                  <strong>{run.issue_title}</strong>
                </span>
              </button>
            </th>
            <td>
              <RunStatus run={run} copy={copy} />
              {phase && <span className="auto-test-table-phase">{phase}</span>}
            </td>
            <td className="auto-test-table-results"><RunResults run={run} copy={copy} /></td>
            <td className="auto-test-table-date">
              <time dateTime={run.started_at}>{date.format(new Date(run.started_at))}</time>
            </td>
            <td className="auto-test-table-duration">
              <span>{runDuration(run, now)}<ChevronRight size={16} aria-hidden="true" /></span>
            </td>
          </tr>;
        })}
      </tbody>
    </table>
  );
}

function IssueDetail({ run, attempts, workspaceId, copy, date, now, pending, busy, perform, onSettings, onBack, onSelect, onStop, onRetest, onReset }: {
  run: AutoTestRun; attempts: AutoTestRun[]; workspaceId: string; copy: Copy; pending: boolean; busy: boolean;
  date: Intl.DateTimeFormat; now: number; perform: (request: () => Promise<unknown>) => Promise<boolean>;
  onSettings: () => void; onBack: () => void; onSelect: (run: AutoTestRun) => void; onStop: () => void; onRetest: () => Promise<void>;
  onReset?: () => void;
}): React.JSX.Element {
  const [historyOpen, setHistoryOpen] = useState(false);
  const historyButton = useRef<HTMLButtonElement>(null);
  const hasAttempts = attempts.length > 1 || run.attempt_count > 1;
  const issue = `https://${run.jira_site}/browse/${run.issue_key}`;
  const phase = phaseLabel(run, copy);

  return (
    <article className="auto-test-detail" aria-labelledby="auto-test-run-title">
      <button className="auto-test-back" type="button" disabled={pending} onClick={onBack}>
        <ArrowLeft size={16} aria-hidden="true" />{copy.runs}
      </button>
      <header className="page-heading auto-test-detail-header">
        <div className="auto-test-detail-title">
          <div className="auto-test-detail-meta">
            <a className="auto-test-issue-link auto-test-issue-key" href={issue} target="_blank" rel="noreferrer">
              {run.issue_key}<ArrowUpRight size={13} aria-hidden="true" />
            </a>
            <RunStatus run={run} copy={copy} />
            {phase && <span role="status">{phase}</span>}
          </div>
          <h1 id="auto-test-run-title" tabIndex={-1}>{run.issue_title}</h1>
        </div>
        <div className="auto-test-toolbar">
          {run.status === "blocked" && <button type="button" className="button button-secondary" onClick={onSettings}>
            <Settings size={15} aria-hidden="true" />{copy.settings}
          </button>}
          {run.status !== "running" && <button type="button" className="button button-secondary"
            disabled={pending || busy || !onReset} onClick={onReset}>
            <RotateCcw size={14} aria-hidden="true" />{copy.reset}
          </button>}
          {run.status === "running" ? (
            <button className="button button-secondary" type="button" disabled={pending || run.stopping} onClick={onStop}>
              <Square size={14} aria-hidden="true" />{run.stopping ? copy.stopping : copy.stop}
            </button>
          ) : (
            <button className="button button-primary" type="button" disabled={pending || busy} onClick={() => void onRetest()}>
              <RotateCw size={14} aria-hidden="true" />{copy.retry}
            </button>
          )}
        </div>
      </header>
      <div className="auto-test-summary panel">
        <div className="auto-test-run-info">
          <dl className="auto-test-run-timing">
            <div><dt><Clock3 size={14} aria-hidden="true" />{copy.started}</dt>
              <dd><time dateTime={run.started_at}>{date.format(new Date(run.started_at))}</time></dd>
            </div>
            {run.finished_at && <div><dt>{copy.finished}</dt>
              <dd><time dateTime={run.finished_at}>{date.format(new Date(run.finished_at))}</time></dd>
            </div>}
            {(run.finished_at || run.status === "running") && <div>
              <dt><Timer size={14} aria-hidden="true" />{copy.duration}</dt><dd>{runDuration(run, now)}</dd>
            </div>}
          </dl>
          {hasAttempts && <button type="button" id="auto-test-attempts-title" ref={historyButton}
            className="auto-test-disclosure" aria-expanded={historyOpen} aria-controls="auto-test-attempts"
            onClick={() => setHistoryOpen(open => !open)}>
            <History size={15} aria-hidden="true" />{copy.attempts}
            <span className="auto-test-count">{attempts.length || run.attempt_count}</span>
            <ChevronDown size={14} aria-hidden="true" />
          </button>}
        </div>
        {hasAttempts && <section id="auto-test-attempts" hidden={!historyOpen} aria-labelledby="auto-test-attempts-title">
          {attempts.length > 0 ? (
            <div className="auto-test-attempt-scroll">
              <table className="auto-test-history auto-test-attempt-table" aria-labelledby="auto-test-attempts-title">
                <thead><tr><th scope="col">{copy.started}</th><th scope="col">{copy.status}</th>
                  <th scope="col" className="auto-test-table-results">{copy.results}</th><th scope="col">{copy.duration}</th></tr></thead>
                <tbody>{attempts.map((attempt) => <tr key={attempt.run_id} className={attempt.run_id === run.run_id ? "is-selected" : undefined}>
                  <th scope="row"><button className="auto-test-attempt-open" type="button"
                    aria-current={attempt.run_id === run.run_id ? "true" : undefined} onClick={() => {
                      onSelect(attempt);
                      setHistoryOpen(false);
                      historyButton.current?.focus();
                    }}>
                    <time dateTime={attempt.started_at}>{date.format(new Date(attempt.started_at))}</time>
                  </button></th>
                  <td><RunStatus run={attempt} copy={copy} /></td>
                  <td className="auto-test-table-results"><RunResults run={attempt} copy={copy} /></td>
                  <td className="auto-test-attempt-duration">{runDuration(attempt, now)}</td>
                </tr>)}</tbody>
              </table>
            </div>
          ) : <p className="auto-test-running-empty" role="status">{copy.loading}</p>}
        </section>}
        {outcomes.some(name => run.counts[name]) && <dl className="auto-test-outcomes">
          {outcomes.filter(name => name !== "not_run" || run.counts.not_run).map(name => (
            <div key={name} className={run.counts[name] ? `has-count is-${name}` : undefined}>
              <dt>{copy[name]}</dt><dd>{run.counts[name] ?? 0}</dd>
            </div>
          ))}
        </dl>}
        {run.detail && <RunMessage key={`message-${run.run_id}`} message={run.detail} blocked={run.status === "blocked"} />}
        {run.current_case_id && <p className="auto-test-current-case">
          {run.current_case_id}{run.current_step && run.total_steps ? ` · ${copy.step} ${run.current_step}/${run.total_steps}` : ""}
        </p>}
        {run.has_log && <RunLog key={run.run_id} workspaceId={workspaceId} runId={run.run_id}
          active={run.status === "running"} copy={copy} />}
      </div>
      <RunDetail key={run.run_id} run={run} workspaceId={workspaceId} copy={copy} pending={pending} busy={busy} perform={perform} />
    </article>
  );
}

function RunMessage({ message, blocked }: { message: string; blocked: boolean }): React.JSX.Element {
  const [headline, ...lines] = message.trim().split("\n");
  return <div className={`auto-test-message${blocked ? " is-blocked" : ""}`}>
    {blocked && <CircleAlert size={16} aria-hidden="true" />}
    {lines.length ? <details>
      <summary>{headline}<ChevronDown size={15} aria-hidden="true" /></summary>
      <pre>{lines.join("\n")}</pre>
    </details> : <span>{headline}</span>}
  </div>;
}

function RunDetail({ run, workspaceId, copy, pending, busy, perform }: {
  run: AutoTestRun; workspaceId: string; copy: Copy; pending: boolean; busy: boolean;
  perform: (request: () => Promise<unknown>) => Promise<boolean>;
}): React.JSX.Element {
  const { locale } = useI18n();
  const [preview, setPreview] = useState<EvidenceFile>();
  const [detail, setDetail] = useState<AutoTestRunDetail>();
  const [detailError, setDetailError] = useState<string>();
  const counts = JSON.stringify(run.counts);
  useEffect(() => {
    const controller = new AbortController();
    void dashboardApi.autoTestRun(workspaceId, run.run_id, controller.signal).then((value) => {
      if (!controller.signal.aborted) { setDetail(value); setDetailError(undefined); }
    }).catch((error: unknown) => {
      if (!controller.signal.aborted) setDetailError(error instanceof Error ? error.message : copy.previewFailed);
    });
    return () => controller.abort();
  }, [workspaceId, run.run_id, run.status, run.phase, run.detail, run.jira.status, run.artifacts.length, run.current_case_id, run.current_step, run.has_log, counts, copy.previewFailed]);
  const fileBase = `/api/workspaces/${workspaceId}/auto-test/runs/${run.run_id}/artifacts/`;

  return <>
      {!!detail?.blocked_origins?.length && <section className="auto-test-diagnostics">
        <h2>{copy.blockedOrigins}</h2><ul>{detail.blocked_origins.map(origin => <li key={origin}>{origin}</li>)}</ul>
      </section>}
      {detailError && <p role="alert">{detailError}</p>}
      {detail && detail.cases.length > 0 && <section className="panel auto-test-cases">
        <div className="panel-heading"><h2>{copy.cases}<span className="auto-test-count">{detail.cases.length}</span></h2></div>
        {detail.cases.map(item => <TestCase key={item.case_id} item={item} copy={copy} runMessage={run.status === "blocked" ? run.detail : ""}
          fileBase={fileBase} onPreview={setPreview} />)}
      </section>}
      {detail && detail.gaps.length > 0 && <section className="auto-test-case-list"><h2>{copy.gaps}</h2>
        <ul>{detail.gaps.map((gap, index) => <li key={index}>{gap}</li>)}</ul></section>}
      {detail && detail.criteria.length > 0 && <section className="auto-test-case-list"><h2>{copy.criteria}</h2>
        <dl className="auto-test-criteria">{detail.criteria.map((criterion) => <div key={criterion.id}>
          <dt>{criterion.id}</dt><dd>{criterion.quote}</dd>
        </div>)}</dl>
      </section>}
      {detail && (detail.model_name || detail.revisions.length > 0 || Object.keys(detail.builds).length > 0) &&
        <section className="auto-test-case-list"><h2>{copy.provenance}</h2>
          {detail.model_name && <p>{detail.model_name}</p>}
          {detail.revisions.map((revision) => <p key={revision.repository}>{revision.repository}@{revision.branch} ({revision.sha.slice(0, 8)})</p>)}
          {Object.entries(detail.builds).map(([platform, build]) => <p key={platform}>{platform}: {build}</p>)}
        </section>}

      {run.artifacts.length > 0 && (
        <section className="auto-test-evidence" aria-labelledby="auto-test-evidence-title">
          <h2 id="auto-test-evidence-title">{copy.files}</h2>
          <ul>
            {run.artifacts.map((file) => {
              const Icon = file.kind === "workbook" ? FileSpreadsheet : file.kind === "screenshot" ? Image : Video;
              const typeLabel = file.kind === "screenshot" ? copy.screenshot : copy.recording;
              const label = file.kind === "workbook" ? copy.workbook
                : [typeLabel, file.case_id, testTargetLabel(file.platform, file.target, locale), file.attempt && file.attempt > 1 ? `#${file.attempt}` : ""].filter(Boolean).join(" · ");
              const url = fileBase + encodeURIComponent(file.filename);
              return (
                <li key={file.filename}>
                  <button className="auto-test-file-preview" type="button" title={file.filename} aria-haspopup="dialog"
                    onClick={() => setPreview({ kind: file.kind, url, label })}>
                    <Icon size={17} className={`auto-test-file-icon is-${file.kind}`} aria-hidden="true" />
                    <strong className="auto-test-file-name">{label}</strong>
                  </button>
                  <a className="auto-test-file-action" href={url} download
                    aria-label={`${copy.download} ${label}`} title={copy.download}>
                    <Download size={15} aria-hidden="true" />
                  </a>
                </li>
              );
            })}
          </ul>
        </section>
      )}
      {preview && <EvidencePreview file={preview} copy={copy} onClose={() => setPreview(undefined)} />}

      {run.publishable && (
        <section className="auto-test-publication" aria-label={copy.publication}>
          <div>
            <div className="auto-test-publication-status">
              <h2>{copy.publication}</h2>
              <span className={`status-pill status-${run.jira.status === "published" ? "ready" : run.jira.status === "failed" ? "warning" : "neutral"}`}>{copy[run.jira.status]}</span>
            </div>
            {run.jira.detail && <p className="auto-test-notes">{run.jira.detail}</p>}
          </div>
          {run.jira.status !== "published" && (
            <button className="button button-secondary" type="button" disabled={pending || busy}
              onClick={() => void perform(() => dashboardApi.publishAutoTest(workspaceId, run.run_id))}>
              {copy.publish}
            </button>
          )}
        </section>
      )}
  </>;
}

function TestCase({ item, copy, runMessage, fileBase, onPreview }: {
  item: AutoTestCaseDetail; copy: Copy; runMessage: string; fileBase: string; onPreview: (file: EvidenceFile) => void;
}): React.JSX.Element {
  const { locale } = useI18n();
  const tone = { passed: "ready", failed: "danger", blocked: "warning", review: "neutral", not_run: "neutral" };
  return <details className="auto-test-case">
    <summary>
      <span className="auto-test-issue-key">{item.case_id}</span>
      <strong>{item.title}</strong>
      <span className="auto-test-case-meta">{[item.path, ...item.ac_refs].filter(Boolean).join(" · ")}</span>
      <span className={`status-pill status-${tone[item.status]}`}>{copy[item.status]}</span>
      <ChevronRight size={16} aria-hidden="true" />
    </summary>
    <div className="auto-test-case-body">
      <dl>
        {item.preconditions && <div><dt>{copy.preconditions}</dt><dd>{item.preconditions}</dd></div>}
        {item.test_data && <div><dt>{copy.testData}</dt><dd>{item.test_data}</dd></div>}
        {item.steps.length > 0 && <div><dt>{copy.step}</dt><dd>
          <ol>{item.steps.map((step, index) => <li key={index}>
            <strong>{testTargetLabel(step.platform, step.target, locale)}</strong> {step.action}
          </li>)}</ol>
        </dd></div>}
        <div><dt>{copy.expected}</dt><dd>{item.expected}</dd></div>
        {item.detail && (item.status !== "blocked" || item.detail !== runMessage) && <div><dt>{copy.results}</dt><dd>{item.detail}</dd></div>}
        {item.observations.map((observation, index) => <div key={index}><dt>{copy.observed}</dt>
          <dd><strong>{testTargetLabel(observation.platform, observation.target, locale)}</strong> {observation.actual}</dd>
        </div>)}
      </dl>
      {item.artifacts.filter(file => file.kind !== "workbook").map(file => {
        const label = file.kind === "video" ? copy.recording : copy.screenshot;
        const Icon = file.kind === "video" ? Video : Image;
        return <button key={file.filename} type="button" className="button button-secondary" aria-haspopup="dialog"
          onClick={() => onPreview({ kind: file.kind, url: fileBase + encodeURIComponent(file.filename), label: `${item.case_id} · ${label}` })}>
          <Icon size={15} aria-hidden="true" />{label}
        </button>;
      })}
    </div>
  </details>;
}

function RunLog({ workspaceId, runId, active, copy }: {
  workspaceId: string; runId: string; active: boolean; copy: Copy;
}): React.JSX.Element {
  const [open, setOpen] = useState(false);
  const [content, setContent] = useState<string>();
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    let refreshing = false;
    async function refresh(): Promise<void> {
      if (refreshing) return;
      refreshing = true;
      try {
        const log = await dashboardApi.autoTestLog(workspaceId, runId, controller.signal);
        if (!controller.signal.aborted) { setContent(log); setFailed(false); }
      } catch {
        if (!controller.signal.aborted) setFailed(true);
      } finally {
        refreshing = false;
      }
    }
    void refresh();
    const timer = active ? window.setInterval(() => void refresh(), 2500) : undefined;
    return () => { controller.abort(); window.clearInterval(timer); };
  }, [workspaceId, runId, active, open]);

  return <section className="auto-test-log-section">
    <button type="button" className="auto-test-disclosure" aria-expanded={open} aria-controls="auto-test-run-log"
      onClick={() => setOpen(value => !value)}>
      <Terminal size={15} aria-hidden="true" />{copy.log}<ChevronDown size={14} aria-hidden="true" />
    </button>
    <div id="auto-test-run-log" hidden={!open}>
      {failed ? <p role="alert">{copy.logFailed}</p>
        : content === undefined ? <p role="status">{copy.logLoading}</p>
        : <pre className="auto-test-log" tabIndex={0}>{content}</pre>}
    </div>
  </section>;
}
