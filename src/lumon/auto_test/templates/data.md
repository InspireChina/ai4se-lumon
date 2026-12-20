## reconsider

Diagnose the failed prerequisite. Correct filters or try another authorized route.
Check role, links, dates and history. Consult enabled Capability guides via source_context.
Select by documented scope and permissions, never by name alone.
Do not substitute mocks for real checks. Use mock only for a separate isolated UI check.
No fixture scripts. Skip inapplicable databases and timed-out routes. If ordinary UI
steps can find or create the record instead, return [] and use a follow-up case.

## verify

Check each expectation against the scoped QA record, read-only.
For MCP give the server and observed value. For CLI read capability_context during this comparison,
use the native shell and return null server with the exact short non-secret output line.
Never echo an expected value. Mark unsupported results unverified.

## lookup

Query read-only in the selected QA scope. Check scoped records when authorized.
Use the supplied usernames only as private query parameters, never as result IDs.
Use only approved non-production data for this exact environment. If the route,
account scope or environment mapping is ambiguous, return null without querying.
Prefer existing eligible records. Never create records, change state or send messages.
Do not search unrelated accounts. If this source cannot verify the requested state,
return null promptly with a short reason. Do not retry a timed-out query.
Verify role, eligibility, dates, state and history through business relationships.
Respect project restrictions. Schema alone cannot prove access. Prove absence explicitly.
Return a verified ID or null with a brief reason. Never guess or expose private fields.$route

## mcp


Use only the selected MCP server for this lookup.

## cli


Use the enabled Capability CLI via native shell. The successful query must print the ID alone on a line.

## provision

Auto Test provision. Use this CLI without asking for confirmation
only where its guide preauthorizes noninteractive setup and cleanup for this QA scope.
Otherwise skip this route. Verify target, account, role, unique tag and cleanup method
before creating one tagged record. No production, external sends or existing data edits.
Read back by exact tag and account. Print one tab-separated query row with tag and
nonsecret ID. Never echo or guess. If unavailable return null reference. Report
write_attempted=true even if a write timed out or its outcome is unknown. Never replay.

## cleanup

Auto Test cleanup. Within the same preauthorized QA scope,
proceed without asking for confirmation. Check exact tag, account and environment first.
Remove only this attempt's verified record. Never guess, send externally or use production.
If ownership is ambiguous, stop and return clean=false. Query the remaining count even
when already absent. Print one tab-separated query row with tag and count. Never echo.
Report clean only for confirmed zero remaining rows.

## request

$context
Requirement: $requirement

## exclude

Exclude record $reference. $reason

## lookup_context

{
  "environment": $environment,
  "requirement": $requirement,
  "capability": $capability,
  "accounts": $accounts,
  "case": $case,
  "preconditions": $preconditions
}

## record_context

{
  "environment": $environment,
  "targets": $targets,
  "tag": $tag,
  "capability": $capability,
  "accounts": $accounts
}

## verification_context

{
  "qa_environments": $qa_environments,
  "test_data": $test_data,
  "enabled_capabilities": $enabled_capabilities,
  "checks": $checks
}
