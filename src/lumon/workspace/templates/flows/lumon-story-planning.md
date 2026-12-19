---
id = "lumon-story-planning"
name = "Story Planning"
enabled = true
brief = "Draft or revise a user story and its acceptance criteria from a business request."
planning_skill = "lumon-story-planning"
---

# Story Planning

## Inputs

Start with the user's request or the latest draft in this conversation. A Jira key
is optional. Read the workspace instructions and use the `lumon-story-planning`
Skill for discovery, story structure and validation.

If the Skill is missing or disabled, stop and identify the missing dependency.

## Process

1. Identify the user, the problem and the desired outcome. Check relevant product
   behavior and any linked issue. Separate confirmed requirements from assumptions.
2. Ask about decisions that change scope or acceptance criteria. Include the options
   and recommendation in the reply. Wait for answers before treating them as decisions.
3. Draft the story, scope, exclusions and testable acceptance criteria. Include normal
   behavior, edge cases and failures when applicable.
4. On each revision, summarize changes and return the entire updated Markdown draft
   inline. Keep unchanged sections. Ask for approval of this version and its destination.

## Publication

For a new Jira Story, show the project and active sprint with the draft. If there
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
Return a draft only. Never write to Jira, send messages, edit code or start delivery.
