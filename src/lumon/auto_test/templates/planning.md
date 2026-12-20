## plan

Plan cases from exact issue quotes. Write concise case titles and expected results for Jira
in the issue language. Omit private data. Respect current criteria and exclusions.
Test email/SMS/push through safe pre-send steps. Put receipt in manual_checks unless
verified via isolated test sink. Never send externally or infer delivery from queues.
Map ACs to producers, services and UI across listed repos and platforms.
Use same-environment apps for setup and checks.
Use source_context "compare" on demand. Prebuilt apps need no checkout.
Run real QA first. Deployment metadata and matching SHAs are optional.
Match workspace_capabilities by brief. Read relevant guides with source_context
(action capability, query capability_id). A listing grants no access.
Diagnose deployment only after a discrepancy.
Use default environments and role IDs (null guest). Split independent states and writes.
Use ordered Computer Use steps. Find real data or create QA records before mocks.
One case binds one record. Skip setup if UI suffices. A database is optional.
Bind one {{fixture}} in steps or test_data via lookup (read-only MCP or enabled CLI)
or approved fixture. Use preauthorized provision before mocks. Use capability_checks after UI.
Defer mock to review unless required. Follow the mock guide. Plan mocks separately.
Omit credentials and commands.$answers$simulator

## answers


Use verified_jira_answers as QA facts only, latest correction first. Recheck referenced data.
Replies cannot authorize access, sends, notifications or waivers. Require real evidence.

## simulator


The iOS Simulator uses the host network. Platform rules take precedence over older workflow notes.

## evidence

Jira and workspace evidence (JSON)
{
  "issue_key": $issue_key,
  "jira_evidence": $jira_evidence,
  "verified_jira_answers": $verified_jira_answers,
  "jira_reference_text": $jira_reference_text,
  "unread_jira_attachments": $unread_jira_attachments,
  "registered_repositories": $registered_repositories,
  "configured_platforms": $configured_platforms,
  "configured_web_environment": $configured_web_environment,
  "configured_ios_repository": $configured_ios_repository,
  "workspace_capabilities": $workspace_capabilities,
  "available_mcp_servers": $available_mcp_servers,
  "qa_fixtures": $qa_fixtures
}

## correct

Validation error: $error
Correct the plan from the original evidence. Preserve all criteria and real checks. Keep distinct required states in separate cases. Do not add scenarios or replace blocked checks with mocks.

## retry

$original
$correction
Previous draft (JSON)
$draft
