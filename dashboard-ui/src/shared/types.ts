export type AgentAccessEntry = {
  subject_id: string;
  kind: "user" | "group";
  name: string | null;
  status: "pending" | "allowed" | "ignored";
  last_seen: string;
};

export type AgentAccess = { app_id: string; entries: AgentAccessEntry[] };

export type WorkspaceHealth = "ready" | "missing" | "invalid";

export type View = "overview" | "settings" | "repositories" | "agent" | "auto-delivery" | "auto-scan" | "auto-test" | "flows" | "capabilities" | "skills";

export type TestLoginProfile = {
  note: string;
} & ({
  username?: undefined;
  password?: undefined;
  credential_id?: undefined;
  username_variable: string;
  password_variable: string;
} | {
  username: string;
  password?: string | null;
  credential_id?: string | null;
  username_variable?: string;
  password_variable?: string;
});

export interface TestSetupStep {
  action: "click" | "fill" | "wait";
  selector: string;
  environment_variable: string;
}

export interface TestPlatformEnvironment {
  name: string;
  kind: "development" | "test" | "staging" | "uat";
  description: string;
  startup_command: string;
  app_url?: string;
  fetch_url?: string | null;
  build_command?: string;
  app_path?: string;
  bundle_id?: string;
  setup?: TestSetupStep[];
  accounts: TestLoginProfile[];
}

export type TestPlatform = "web" | "ios" | "android";

export interface TestPlatformProfile {
  name: string;
  platform: TestPlatform;
  repository: string;
  environments: TestPlatformEnvironment[];
}

export interface JiraColumn {
  label: string;
  status: string;
  aliases: string[];
}

export interface AutoTestSettings {
  platforms?: TestPlatformProfile[] | null;
  registered_repositories?: string[];
  platforms_version?: string;
  fetch_url_previews?: Record<string, Record<string, string>>;
  enabled: boolean;
  schedule_expression: string;
  jira_site: string;
  jira_project: string;
  trigger_jql: string;
  qa_status: string;
  blocked_status: string;
  done_status?: string;
}

export interface AutoTestWorkflow {
  source: string;
  revision: string;
  saved: boolean;
}

export type CasePlatform = TestPlatform | "backend";

export interface StageTiming<Stage extends string = string> {
  stage: Stage;
  started_at: string;
  finished_at: string | null;
}

export interface AutoTestRun {
  pilot?: boolean;
  stage_timings?: StageTiming<"preflight" | "claiming" | "preparing" | "testing">[];
  run_id: string;
  issue_key: string;
  issue_title: string;
  jira_site: string;
  started_at: string;
  finished_at: string | null;
  status: "running" | "completed" | "blocked" | "stopped" | "interrupted";
  phase: string;
  detail: string;
  stopping: boolean;
  publishable: boolean;
  pending_questions?: string[];
  manual_count?: number;
  attempt_count: number;
  current_case_id?: string | null;
  current_step?: number | null;
  total_steps?: number | null;
  has_log?: boolean;
  counts: Partial<Record<"passed" | "failed" | "review" | "blocked" | "not_run", number>>;
  artifacts: {
    filename: string;
    kind: "workbook" | "screenshot" | "video" | "record";
    case_id: string | null;
    platform: CasePlatform | null;
    target?: string | null;
    step?: number | null;
    purpose?: "acceptance" | "diagnostic" | null;
    attempt: number | null;
    ac_refs?: string[];
    simulated?: boolean | null;
    sha256?: string | null;
    summary?: string | null;
  }[];
  jira: {
    status: "pending" | "published" | "partial" | "failed"; detail: string; comment_id: string | null;
    publication_version?: 1 | 2; question_comment_id?: string | null;
    done_confirmed?: boolean; manually_completed_at?: string | null;
  };
}

export interface AutoTestCaseDetail {
  superseded_by?: string | null;
  case_id: string; title: string; path: string; primary_platform: CasePlatform;
  platforms: CasePlatform[]; ac_refs: string[]; preconditions: string; test_data: string;
  targets?: [CasePlatform, string | null][];
  steps: { platform: CasePlatform; action: string; target?: string | null }[]; expected: string;
  capability_checks?: string[];
  simulated?: boolean;
  status: "passed" | "failed" | "review" | "blocked" | "not_run"; detail: string;
  observations: { platform: CasePlatform | "capability"; target?: string | null; expected: string; actual: string; matched: boolean }[];
  artifacts: AutoTestRun["artifacts"];
}

export interface AutoTestManualCase {
  case_id: string; title: string; ac_refs: string[];
  primary_platform: CasePlatform; target: string; environment: string; reason: string;
  preconditions: string[]; test_data: string[];
  steps: { action: string; expected: string; platform?: CasePlatform | null; target?: string | null }[];
}

export interface AutoTestRunDetail extends AutoTestRun {
  model_name: string; pilot: boolean;
  revisions: { repository: string; branch: string; sha: string }[];
  criteria: { id: string; quote: string; gap: string | null }[];
  builds: Record<string, string>; gaps: string[]; cases: AutoTestCaseDetail[];
  manual_checks?: (AutoTestManualCase | { ac_refs: string[]; action: string; expected: string })[];
  blocked_origins?: string[];
}

export interface AutoTestPreflight {
  ready: boolean;
  checks: { name: string; status: "ready" | "blocked" | "restricted" | "skipped"; detail: string }[];
  qa_variables: Record<string, boolean>;
}

export interface AutoTestWorkbookSheet {
  name: string;
  rows: string[][];
}

export interface AutoTestHistory {
  runs: AutoTestRun[];
  attempts: AutoTestRun[];
  active_run: AutoTestRun | null;
  poll: { status: string; detail: string; checked_at: string } | null;
  starting: boolean;
}

export interface WorkspaceSkill {
  id: string;
  name: string;
  description: string;
  path: string;
  source: string;
  enabled: boolean;
  codex_enabled: boolean;
}

export interface SkillInventory {
  skills: WorkspaceSkill[];
  error_count: number;
}

export type ChatKind = "all" | "group" | "direct";
export type ReplyStatus = "sent" | "failed" | "unknown";

export interface ChatInteraction {
  run_id: string;
  started_at: string;
  chat_id: string;
  chat_type: string;
  sender_id: string;
  chat_name: string | null;
  sender_name: string | null;
  input_preview: string;
  output_preview: string;
  status: string;
  reply_status?: ReplyStatus | null;
  duration_seconds: number | null;
  trace_url: string | null;
}

export interface ChatInteractionPage {
  items: ChatInteraction[];
  total: number;
}

export interface ChatInteractionDetail {
  run_id: string;
  input_text: string;
  output_text: string;
  reply_status?: ReplyStatus | null;
}

export type AgentReasoningEffort = string;

export const agentScenarios = ["agent", "auto-delivery", "auto-scan", "auto-test", "workflow"] as const;
export type AgentScenario = typeof agentScenarios[number];
export interface ScenarioOverride {
  model?: string | null;
  reasoning_effort?: AgentReasoningEffort | null;
}
export type ScenarioOverrides = Partial<Record<AgentScenario, ScenarioOverride>>;

export interface DeliveryRun {
  recovery?: "interrupted" | "unconfirmed" | null;
  stage_timings?: StageTiming<"discover" | "claim" | "implementation" | "verification" | "handoff">[];
  run_id: string;
  story_key: string;
  story_title: string;
  state: "running" | "completed" | "failed" | "blocked" | "stopped";
  attempt?: number;
  attempt_started_at?: string | null;
  checkpoint?: string | null;
  stopping?: boolean | null;
  phase: string;
  started_at: string;
  finished_at: string | null;
  jira_url: string | null;
  repository: string | null;
  branch: string | null;
  pull_request_url: string | null;
  verification_summary: string | null;
  detail: string | null;
  reason: string | null;
  poll_id: string | null;
  duration_seconds: number | null;
}

export interface DeliveryPoll {
  run_id: string;
  state: "running" | "idle" | "completed" | "failed" | "stopped";
  phase: string;
  started_at: string;
  finished_at: string | null;
  detail: string;
  duration_seconds: number | null;
}

export interface DeliveryHistory {
  runs: DeliveryRun[];
  polls: DeliveryPoll[];
}

export interface DeliveryActivity {
  at: string;
  phase: string;
  detail: string;
  command?: string | null;
  operation_id?: string | null;
  exit_code?: number | null;
}

export interface AgentModel {
  model: string;
  display_name: string;
  description: string;
  default_reasoning_effort: AgentReasoningEffort;
  supported_reasoning_efforts: AgentReasoningEffort[];
}

export interface CodexCliStatus {
  status: "update_available" | "up_to_date" | "check_failed" | "cli_unavailable";
  binary_path: string;
  installed_version: string | null;
  latest_version: string | null;
}

export interface BootstrapState {
  version: string;
  workspace_count: number;
  has_workspaces: boolean;
}

export type DependencyState = "ready" | "missing" | "needs_login" | "incompatible" | "error";

export interface SetupReport {
  checks: { name: string; state: DependencyState; action: string | null; documentation_url: string | null; required?: boolean }[];
  hosts: string[];
  ready: boolean;
  all_ready?: boolean;
  agent_configured: boolean;
}

export interface WorkspaceListItem {
  workspace_id: string;
  name: string;
  path: string;
  registered_at: string;
  health: WorkspaceHealth;
  detail: string;
}

export interface RepositoryOverview {
  name: string;
  path: string;
  branch: string;
  health: "ready" | "unhealthy";
  detail: string;
  remote_only?: boolean;
  mcp_server?: string | null;
  remote_name?: string | null;
  auto_scan?: boolean;
  auto_delivery?: boolean;
}

export interface WorkspaceOverview {
  workspace_id: string;
  name: string;
  path: string;
  created_at: string;
  lumon_version: string;
  repositories: RepositoryOverview[];
  repositories_version?: string;
  workflow_schedules: WorkflowSchedule[];
}

export interface WorkflowSchedule {
  flow_id: string;
  name: string;
  enabled: boolean;
  schedule_expression: string;
}

export type VisualEnvironmentStatus = "ready" | "missing" | "error" | "unsupported";

export interface VisualEnvironmentSnapshot {
  checked_at: string;
  application_status: "unverified";
  environments: {
    platform: "ios" | "android" | "web" | "docker";
    status: VisualEnvironmentStatus;
    running: boolean | null;
    checks: { name: string; status: VisualEnvironmentStatus }[];
  }[];
}

export interface FeishuWebhookSettings {
  enabled: boolean;
  configured: boolean;
  masked_url: string | null;
}

export type DeliveryPublishMode = "local" | "branch" | "pr" | "direct";

export type DeliveryStatuses = { start: string; done: string; blocked: string };

export interface AutoDeliverySettings {
  enabled: boolean;
  feishu_notifications?: boolean;
  statuses?: DeliveryStatuses | null;
  schedule_expression: string;
  jira_site: string;
  trigger_jql: string;
  publish_mode: DeliveryPublishMode;
  target_branch: string;
}

export interface AutoScanSettings {
  enabled: boolean;
  lookback_days: number;
  create_jira_bugs: boolean;
  schedule_expression: string;
  workflow_description: string;
}

export interface JqlPreviewResult {
  issues: { key: string; summary: string }[];
  error: "configuration" | "missing" | "login" | "permission" | "syntax" | "timeout" | "unavailable" | null;
}

export interface JiraSettings {
  site: string;
  project: string;
}

export interface WorkspaceSettings {
  workspace_id: string;
  feishu_webhook: FeishuWebhookSettings;
  auto_delivery: AutoDeliverySettings;
  auto_scan: AutoScanSettings;
  jira?: JiraSettings & { configured: boolean };
}

export interface FlowRun {
  run_id: string;
  flow_id: string;
  status: "running" | "completed" | "failed";
  started_at: string;
  finished_at: string | null;
  output_markdown: string;
  diagnostic: string;
}

export interface FlowSummary {
  flow_id: string;
  name: string;
  enabled: boolean;
  brief: string;
  path: string;
  valid: boolean;
  error: string | null;
}

export interface FlowDocument extends FlowSummary {
  content: string;
  schedule_enabled: boolean;
  schedule_expression: string;
}

export interface CapabilitySummary {
  capability_id: string;
  name: string;
  enabled: boolean;
  brief: string;
  path: string;
  valid: boolean;
  error: string | null;
}

export interface CapabilityDocument extends CapabilitySummary {
  content: string;
}

export interface AgentObservabilitySettings {
  enabled: boolean;
  provider: string;
  base_url: string;
  sample_rate: number;
  public_key_configured: boolean;
  secret_key_configured: boolean;
  public_key_masked: string | null;
  secret_key_masked: string | null;
}

export interface AgentSettings {
  daemon_running: boolean;
  daemon_pid: number | null;
  enabled: boolean;
  default_workspace_id: string | null;
  agent_provider: string;
  agent_model: string;
  agent_reasoning_effort: AgentReasoningEffort;
  scenario_overrides?: ScenarioOverrides;
  feishu_app_id: string;
  feishu_app_configured: boolean;
  feishu_app_secret_masked: string | null;
  observability: AgentObservabilitySettings;
}

export interface SettingsUpdate {
  jira?: JiraSettings;
  feishu_webhook?: {
    enabled: boolean;
    url?: string;
  };
  auto_delivery?: {
    enabled?: boolean;
    feishu_notifications?: boolean;
    statuses?: DeliveryStatuses | null;
    schedule_expression?: string;
    jira_site?: string;
    trigger_jql?: string;
    publish_mode?: DeliveryPublishMode;
    target_branch?: string;
  };
  auto_scan?: {
    enabled: boolean;
    lookback_days: number;
    create_jira_bugs?: boolean;
    schedule_expression?: string;
    workflow_description?: string;
  };
}

export interface ScanJiraResult {
  repository: string;
  finding_id: string;
  status: "created" | "existing" | "failed" | "unknown";
  jira_key: string | null;
  jira_url: string | null;
  sprint_id: number | null;
  detail: string;
}

export interface ScanFinding {
  title: string;
  severity: string;
  repository: string;
  impact: string;
  trigger: string;
  file: string;
  line_range: string;
  code_snippet: string;
  suggestion: string;
  root_cause: string;
  validation: string;
  issue_id: string;
  issue_status: string;
  jira_result?: ScanJiraResult | null;
  pr_url: string | null;
}

export interface ScanRun {
  stage_timings?: StageTiming<"review" | "report" | "publish" | "feishu">[];
  run_id: string;
  state: string;
  phase: string;
  started_at: string;
  finished_at: string | null;
  lookback_days: number;
  repositories_scanned: number;
  repositories_failed: number;
  findings: ScanFinding[];
  failures: string[];
  hook_results: string[];
  jira_results?: ScanJiraResult[];
  can_retry_publish?: boolean;
  html_available: boolean;
  pdf_available: boolean;
  duration_seconds: number | null;
  stopping?: boolean | null;
}

export interface AgentObservabilityUpdate {
  enabled: boolean;
  base_url: string;
  sample_rate: number;
  public_key?: string;
  secret_key?: string;
  clear_credentials?: boolean;
}

export interface AgentSettingsUpdate {
  enabled: boolean;
  default_workspace_id: string | null;
  agent_model: string;
  agent_reasoning_effort: AgentReasoningEffort;
  scenario_overrides?: ScenarioOverrides;
  feishu_app_id: string;
  feishu_app_secret?: string;
  observability: AgentObservabilityUpdate;
}

export interface InitializeWorkspaceRequest {
  path: string;
  name?: string;
  repositories: string[];
  remote_repositories?: RemoteRepository[];
}

export interface RemoteRepository {
  name: string;
  full_name: string;
  clone_url: string;
  branch: string;
  mcp_server: string;
  auto_scan: boolean;
  auto_delivery: boolean;
}

export interface InitializeWorkspaceResponse {
  status: string;
  workspace: string;
  workspace_id: string;
}

export interface WorkspaceFolderSelection {
  path: string | null;
  cancelled: boolean;
}

export interface WebhookTestResponse {
  success: boolean;
  detail: string;
}

export interface McpServer {
  name: string;
  enabled: boolean;
  transport: "stdio" | "http" | "unknown";
  auth_status: string;
  source: "user" | "project" | "other" | "workspace";
  manageable: boolean;
  description_kind: "figma" | "codex_app" | "computer_use" | "cua_repl" | "node_repl" | null;
  workspace_host?: string | null;
}

export interface McpInventory {
  servers: McpServer[];
  user_version: string | null;
}

export interface McpDiscovery {
  auth_status: string;
  runtime_status: string | null;
  tools: string[];
  failed: boolean;
  total_tools: number;
  description: string | null;
}

export interface McpCreate {
  name: string;
  transport: "stdio" | "http";
  command?: string;
  args?: string[];
  url?: string;
  bearer_token_env_var?: string;
  expected_version: string | null;
}
