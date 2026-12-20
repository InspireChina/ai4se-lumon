---
id = "lumon-technical-planning"
name = "Technical Planning"
enabled = true
brief = "Draft or revise a Technical Plan and Repository Mapping for an approved requirement."
planning_skill = "lumon-technical-planning"
---

# Technical Planning

## Inputs

Start with an approved story, confirmed acceptance criteria or the latest plan in
this conversation. Read the workspace instructions and use the
`lumon-technical-planning` Skill for analysis, plan structure and validation.

If the Skill is missing or disabled, stop and identify the missing dependency.

## Process

1. Confirm the scope and acceptance criteria. Ask about missing business decisions
   in the reply and wait for answers. Do not invent requirements.
2. Trace the relevant code, dependencies and existing tests. Build a Repository
   Mapping listing each affected repository's canonical name and brief
   responsibility (omit local paths, branches and runtime config).
3. Describe the proposed changes, alternatives, compatibility risks and rollback.
   Map each acceptance criterion (`AC1`, `AC2`, ...) to a verification step in a
   traceability table. Preserve the Story's IDs and flag missing evidence.
4. For the first draft and each revision, summarize changes and return the entire
   Markdown plan inline. Keep unchanged sections. Ask for content approval.
   Honor a no-Jira Story across revisions and finish in chat by default.

## Publication

For requested Jira publication, obtain explicit approval of the latest plan and
destination in a later message. Re-read the target issue and check
for concurrent edits. Create or update only its `## Technical Plan` comment, preserve
the description and verify the saved comment. Do not implement the plan.

**Run now and scheduled runs** use only the task assigned to this workflow in the
workspace instructions. If none is assigned, report the missing input and stop.
Return a draft only. Never write to Jira or other systems, save files, send
messages, edit code or start delivery.
