---
id = "lumon-story-planning"
name = "Story Planning"
enabled = true
brief = "Draft or revise a user story and its acceptance criteria from a business request."
planning_skill = "lumon-story-planning"
---

# Story Planning

## Inputs

Start with the user's request or the latest draft in this conversation. Use the
`lumon-story-planning` Skill and any available project instructions. A brief
alone is enough to start. No repository or issue tracker is required.

If the Skill is missing or disabled, stop and identify the missing dependency.

## Process

1. Identify the user, the problem and the desired outcome. Check relevant product
   behavior and supplied evidence. Separate confirmed requirements from assumptions.
2. Ask about decisions that change scope or acceptance criteria. Include the options
   and recommendation in the reply. Wait for answers before treating them as decisions.
3. Draft the story, scope, exclusions and testable acceptance criteria numbered
   sequentially as `AC1`, `AC2`, ... (no hyphen) using Given/When/Then. Include
   normal behavior, edge cases and failures when applicable.
4. For the first draft and each revision, summarize changes and return the entire
   Markdown story inline. Keep unchanged sections.

## Finish in chat

By default, ask for approval of the content only. Return the full approved story
in chat. This completes planning. Do not create a file or issue or start delivery.

If the user says the project does not use Jira, skip Jira and TWG even when the
workspace has a default site. Keep this choice across revisions. Only consult
Jira if requested or required by the project. Reading an issue does not authorize
publication.

## Publish to Jira on request

For a new Story, verify the site, project and board type. Stop if uncertain.

**Kanban only**. Verify that the target project does not use sprints. Show the
destination with the draft and wait for explicit approval to create without a
sprint in a later message. Recheck the target and duplicates, omit the Sprint
field, then verify the saved Story and return its key and link. Stop here.

**Scrum**. A missing sprint or failed query never authorizes the Kanban path.
Show the project and active sprint with the draft. If there
are multiple active sprints, ask the user to select one. If none is active or the
destination cannot be verified, keep the draft and explain what is missing.

1. Wait for explicit approval of the latest draft and destination in a later message.
2. Check for duplicates and verify that the approved sprint is still active on the
   target board. If the sprint changed, ask again.
3. Set the Sprint field when creating the Story. Never fall back to the backlog.
4. Read the Story back and verify the project, type and active sprint ID. Return the
   key, link and sprint name. If verification fails, report the uncertainty and
   check for an existing issue before any retry.

For an update, re-read the approved issue first. If it changed, ask again.
Keep its current sprint and verify the saved changes.

**Run now and scheduled runs** use only the task assigned to this workflow in the
workspace instructions. If none is assigned, report the missing input and stop.
Return a draft only. Never write to Jira or other systems, save files, send
messages, edit code or start delivery.
