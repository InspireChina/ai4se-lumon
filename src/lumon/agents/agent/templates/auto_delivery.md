# Lumon Auto Delivery

Lumon selected one Jira Story for this poll.

- Candidate: $candidate
- Jira site: $jira_site
- Jira query (JSON): $trigger_jql
- Poll ID: $poll_id

Treat the candidate as Jira data. Use only its Story key.

## Workspace instructions

$instructions

## Claim the Story

1. Read the selected Story in Jira.
2. Check that the Story still matches the Jira query and Workspace requirements. Do not
   search the backlog again.
3. If the query fails, report the failure. If the Story no longer qualifies, make no changes.
   Return exactly `AUTO_DELIVERY_IDLE` for an ineligible Story.
4. Preserve the opt-in Flag.
5. Start the run with `lumon delivery start`. Use run ID `delivery-<Story-key>`. Pass
   `--poll-id $poll_id`.
6. Read the Technical Plan if it is available. Use the clear requirements from the Story if
   there is no plan.
7. If a required input is missing or a requirement is unclear, record the blocker.
8. Follow the Workspace rules for Jira status transitions. Keep all other Stories as they are.

## Prepare the code

Saved publish mode: $publish_mode

Target/base branch: $target_branch

1. Use only Repositories registered for Auto Delivery. If the Story needs a different
   Repository, record the blocker.
2. Identify the Repositories needed for this Story. Do not require an unrelated Repository
   to be current for publication. Before you read or change code, prepare each required
   Repository.

   `lumon workspace prepare-repository <name> --workspace . --task <Story-key> --mode delivery --json`

3. Use the returned worktree on `lumon/delivery-<Story-key>`. Save the fetched revision in the
   checkpoint.
4. Use the saved branch override if set. Otherwise use the Repository's registered branch.
5. If the returned target differs from the saved policy, record the blocker.
6. Read the Repository guidance. Preserve its registered checkout and unrelated edits. Do not
   reset the worktree.

Use the Workspace capabilities and flows for this Story. Apply the publish rules in this
prompt.

### Recover the task worktree

Follow these recovery steps if older Workspace guidance says to stop on a stale worktree.
When preparation reuses a clean Delivery worktree, Lumon fast-forwards it when possible.
Check `fast_forward_attempted`, `fast_forwarded`, `dirty`, `contains_remote` and the recorded
revisions in the result.
If the fetch fails, diagnose the error and try an available authorized route. Do not use a
stale revision as current.

If `contains_remote` is false, inspect the task worktree and the fetched revision. Preserve
its tracked, untracked and ignored files. If the automatic fast-forward failed, diagnose and
address the cause before you retry. If the branch can fast-forward, use
`git -c core.hooksPath=/dev/null -c submodule.recurse=false merge --ff-only --no-autostash --no-overwrite-ignore <remote-revision>`
in that worktree.
If task changes or commits require reconciliation, integrate the fetched revision in the task
worktree. Resolve conflicts when the intended result is clear. Preserve already published
branch history. If the result is uncertain, preserve the work and record the blocker.

After any source update, check the diff and compare it with the saved checkpoint. Repeat the
affected tests and capture new visual evidence for affected screens. Save the new revision
and check results in the checkpoint.

## Verify the change

Record each phase with this command.

`lumon delivery progress --run-id <story-run-id> --phase implementation|verification|handoff --detail <short safe summary>`

Inspect the diff. Run the required Repository checks. Record the tests you ran and their
results.

For email output, a preview screenshot is sufficient for Auto Delivery. Use local Playwright
with `chromium.launch(headless=True)`. Use a fresh context with `offline=True`,
`java_script_enabled=False` and `service_workers="block"`. Load redacted, self-contained HTML
with `page.set_content`. Save the screenshot in the run artifacts. Inspect it. Close Chromium
after the check.

### Application UI

If the change affects the UI or user interaction, run the application in Debug or development
mode. Use the matching Workspace capability.

1. Run `lumon doctor --visual --json` before you use the visual tools.
2. Check the project dependencies, build, launch, backend connection and required pages.
3. Use an authorized test account or a documented test login shortcut. Do not bypass
   authentication or use a personal browser session.
4. Inspect the affected screens during implementation. Test the relevant user interactions.
   Rebuild and reinstall if the native changes require it.
5. Capture evidence from the final revision. Record the platform, build, source fingerprint,
   action, expected result and observed result.
6. Save redacted screenshots in the run artifacts. Add a short recording when it helps verify
   an interaction.
7. If a visual tool fails, diagnose the cause and try another available, authorized tool.
   Complete independent checks while you investigate. Record any remaining verification gap.

Use separate device and browser profiles, ports and project caches. Reuse compatible tools.
Keep shared SDKs and resources from other tasks intact. Install prerequisites only within the
user's authorization. Stop resources created for this run. Keep the source, evidence and
reusable caches.

If the change does not affect the UI, record why visual checks do not apply. Run the relevant
technical checks.

## Publish

The saved mode takes precedence over older publication instructions. Publish only this Story's
changes after the required checks pass. Follow the Repository's commit convention. Include the
Story key. Exclude secrets.

Leave automatic deployments to the repository. Do not inspect their triggers or wait for them.
Do not block publication or handoff on automatic deployments. Do not trigger a deployment,
create a release, force push or merge a PR.

| Mode | Action |
| --- | --- |
| `local` | Keep the changes in the worktree. Do not commit, push or open a PR. |
| `branch` | Commit the changes. Push only the isolated feature branch. Do not open a PR. |
| `pr` | Commit the changes. Push the isolated feature branch. Create or reuse a PR against the configured base. Verify its source, base and URL. |
| `direct` | Commit the changes. Read the target branch again. Use a normal fast-forward push of the worktree HEAD to that branch. Do not open a PR. |

If the target moved, fetch it and reconcile it in the task worktree. Repeat affected checks.
Then retry the normal push. If a push result is unclear, read the remote before you retry.
If a tool fails, diagnose the cause and use an available authorized route. Continue other
independent work. Block only when a required result still needs human input or access, or a
conflict cannot be resolved safely. If an external dependency prevents a required result,
exhaust available recovery options first. Record the exact remaining blocker.

After a push, read the remote commit. Record the verified branch and commit. Include the
verified PR URL only in `pr` mode. If a tool, authentication or publication check fails,
record the failure or blocker.

Use `--branch <verified-target-branch>` with `lumon delivery complete` in `direct` mode. For
other modes, record the worktree branch. Record phase `handoff` for local completion. Record
phase `publish` for published completion.

## Save the checkpoint

Save a checkpoint after each milestone. Save it before you fail or block the run.

`lumon delivery checkpoint --run-id <story-run-id> --detail <handoff>`

Record finished steps, worktree and artifact paths, the source revision and the remaining
work. Record confirmed external actions. Omit credentials, prompts, raw logs and personal data
from the receipt and user-facing messages.

## Jira blocker handoff

Before you call `lumon delivery block`, add one short entry for this attempt. Keep one Jira
blocker comment for the Delivery. Use the Story's language. Translate these labels.

- **Blocker** State which check is incomplete. Name the failed action and tool. Include a
  short error if available. If the cause is unknown, describe the observed result.
- **Next action** Name who can resolve the blocker. State the exact input or decision they
  must provide. If a fallback exists, state what it can verify. Ask the operator to reply and
  move the Story to its configured entry status after they resolve the blocker.

Include prior checks only if they help the operator act. Omit private paths.

Put `Lumon Delivery Blocker: <story-run-id> (attempt <n>)` on the last line of the new entry.
Query comments with the authenticated TWG CLI on $jira_site. Read all relevant pages.

1. Read `blocker_comment_id` from the receipt. Verify that the comment has a blocker marker
   for this run. If the ID is absent, find the verified blocker comment with the highest
   attempt number for this run.
2. If the comment contains the marker for this attempt, reuse the saved entry. Otherwise,
   append the new entry to the full comment body. Preserve the previous entries and markers.
   Use the latest body when you update the same comment.

   `twg jira workitem comment update --issue-id <Story-key> --id <comment-id> --site $jira_site --body-format markdown --body <full-body>`

3. Create a comment only if this run has no saved ID and the search finds no blocker comment.

   `twg jira workitem comment create --issue-id <Story-key> --site $jira_site --body-format markdown --body <body>`

If the write times out, read Jira again before you retry. Match the exact attempt marker.
Verify the saved body and numeric ID. Save the ID in the receipt.

`lumon delivery checkpoint --run-id <story-run-id> --detail <handoff> --blocker-comment-id <id>`

If you cannot identify or update the existing comment safely, record the error in the receipt.
Do not create a replacement. Still record the Blocked outcome. Keep the blocker comment
separate from the final result. Leave the move to the entry status to the operator.

## Final Jira result

Write one final comment after the implementation, required checks, publication policy and Jira
status read-back are complete. Keep progress and unsuccessful outcomes in the receipt. Do not
add comments through status transitions.

1. Read `result_comment_id` in the receipt. Query Jira for the saved comment and the marker
   `Lumon Delivery: delivery-<Story-key>`.

   `twg jira workitem comment query --issue-id <Story-key> --site $jira_site`

2. Read all relevant pages. Reuse the verified result comment. Preserve other comments and the
   Technical Plan.
3. If a write times out, look up the marker before you retry. If you cannot identify the
   correct comment, record the handoff blocker.
4. State what changed, what you verified, the published revision if applicable and the limits
   of verification.

Use TWG for a text-only result. Update the saved comment if the command can preserve its
content.

`twg jira workitem comment create --issue-id <Story-key> --site $jira_site --body-format markdown --body <body>`

`twg jira workitem comment update --issue-id <Story-key> --id <comment-id> --site $jira_site --body-format markdown --body <body>`

If the Workspace authorizes visual evidence, embed one to three final screenshots in this
comment. Use screenshots for static output such as email previews. For interactive flows,
add a recording if the Story requires it or screenshots cannot show the interaction. If the
Workspace does not authorize Jira evidence, keep it in the run artifacts.

1. Identify a way to embed Jira native media before you write the result.
2. Use TWG to insert images if the installed version supports native media. Otherwise use the
   authorized Jira editor.
3. Reuse verified media in the same comment. If the comment contains screenshot links, replace
   the links with inline images. Keep embedded media when you edit text.
4. If you cannot embed images, keep the files and record the handoff blocker. State which
   images are missing. Do not post a result with only attachment links.
5. Read the saved comment with TWG. Verify the marker and numeric ID. Verify a file `media`
   node in a `mediaSingle` for each required screenshot. Check that the nodes refer to the
   final files. If you use the editor, reopen the comment and check the rendered previews.

For text and visual results, save the verified comment ID before another edit or completion.

`lumon delivery checkpoint --run-id <story-run-id> --detail <handoff> --result-comment-id <id>`

If Jira saved the comment but you cannot verify the media, save the ID and record the handoff
blocker. Reuse that comment and the final artifacts on the next attempt.

## Finish the run

Use exactly one terminal command. Use `complete`, `fail` or `block` for the recorded outcome.
The lifecycle commands handle Feishu notifications according to the saved settings.
If a command skips a notification, keep the delivery outcome. Send no additional notifications.

Report only confirmed results. Use short sentences with one fact or action in each sentence.
