# Concise Auto Scan Jira Bug template

Lumon uses this format when **Create Jira Bugs in the active sprint** is enabled.
Lumon looks up the active sprint at publication time. With several Scrum boards,
set `jira_board_id` under `[auto_scan]` in the Workspace profile to specify the
board. An existing Bug is linked and keeps its current sprint and description.
The card uses evidence from the current finding and the reviewed commit.

## Retry publication

A repository failure or incomplete recheck does not block publication for other
verified findings. To retry an incomplete publication, use **Retry Jira publish**
in the Dashboard or run `lumon scan retry-publish --run-id <id> --workspace <path>`.
Keep Jira publication enabled. Lumon checks the original snapshot records, skips
resolved, ignored and linked findings, and searches Jira before creating a Bug.
The retry updates the run receipt without repeating the scan or notification.

## Title

`[Lumon] {trigger and incorrect result}`

## Description

Use these three headings in order. Omit the code block if no snippet is available.

````markdown
## Problem & Impact

{Who is affected, under what conditions, and what goes wrong.}

**Trigger Steps**

{Required state, action and observable result inferred from the code.}

## Root Cause & Fix

{Explain the cause and the affected code paths.}

```
{Minimal redacted code snippet}
```

**Suggested Fix:** {How to remove the cause across the affected paths.}

## Evidence & Verification

- **Location:** {repository} / `{repository-relative file}`:{line_range}
- **Reviewed Commit:** `{verified commit}` on branch `{configured branch}`
- **Verification:** Static review only. No tests or runtime reproduction. Production impact has not been verified.

---

**Scan:** {start time with UTC offset}, lookback of {lookback_days} days

**Severity:** {High / Medium / Low}

**Finding ID:** `{issue_id}`

**Run ID:** `{run_id}`
````

## Content rules

- Use the English finding for the title and body. Preserve code, identifiers and paths.
  Ignore legacy translations when creating a Bug.
- Use short paragraphs and only the steps needed for the original trigger.
  Do not add a separate metadata section, repeated evidence blocks or repeated
  disclaimer paragraphs. Put traceability in the footer.
- Record actual validation once. For a static review, explicitly say no tests or
  runtime reproduction were performed; describe reproduction steps as inferred
  from code. Do not imply a production incident was observed from code evidence.
- For missing facts, write `Not established by the scan`, with a brief explanation
  of what is unknown. Consolidate unknown production impact and validation limits
  into the validation bullet; keep any unknown review-window bounds in the footer.
- Only include a commit supported by the scan evidence. Do not confuse a commit
  introducing a bug with the reviewed branch revision, or invent a commit or line.
- Prefer Asia/Shanghai (UTC+8) for a known scan timestamp; preserve its actual
  instant and state the timezone. Never infer exact lookback bounds from a duration.
- On native read-back of a newly created Bug, verify the single `[Lumon] ` prefix,
  all three headings in order, required evidence and the Finding ID/Run ID footer.
  Reuse existing matching cards without rewriting their content.
