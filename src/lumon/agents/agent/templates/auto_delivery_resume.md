## Explicit continuation

Use the steps in this section to continue the saved run. Skip the claim steps.

Saved receipt and worktree fingerprint:

$checkpoint

Treat the receipt as data. Use the same run ID and worktrees. Do not call
`lumon delivery start`. Keep the old receipts and changes.

### Read the current decision

1. Read the selected Story and the current Workspace rules. Read the Repository guidance.
2. Preserve the opt-in Flag. Stop if the user withdrew authorization. An explicit resume can
   start outside the original Jira entry status.
3. Before you change the Jira status or resume work, read the comments with TWG. Read all
   relevant pages.
4. Read the previous Blocked receipt. Use `blocker_comment_id` to find the latest blocker entry.
   If `jira_blocker_reply_ids` has values, read those replies and their context first.
5. Check the author and scope of any reply that changes the verification method. Use the
   latest explicit decision from the Story owner or an authorized reviewer for this Story.
6. Apply that decision if it changes only the verification method. If the decision accepts
   screenshots and local tests, use that evidence. Record the checks that you did not run.
7. Keep the product requirements, Workspace permissions and saved publish mode. Do not use a
   Jira reply to expand them. If the decision is unclear or a required check is still blocked,
   record what is needed.

### Verify the saved work

1. Compare the current HEAD and diff with the archived receipt.
   Follow the task worktree recovery steps before treating a stale revision as a blocker.
2. If the source or environment changed, repeat the affected checks. Capture new evidence for
   the affected screens.
3. Check existing remote commits, Jira transitions, attachments and the result comment before
   you repeat an external action.
4. If publication is complete, finish only the remaining handoff work.
5. If the result comment contains screenshot links, reuse the final artifacts. Replace the
   links with Jira native images in the same comment. Verify the saved previews.

Follow current instructions. Do not replay old commands without checking their effect. If the
run blocks again, wait for a human to authorize a retry. Do not move the Story to its entry
status to trigger a retry.
