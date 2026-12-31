# Lumon Dashboard

## Start

The Dashboard is a local-only Python API with a bundled React frontend:

```text
lumon ui
lumon ui --no-open
lumon ui --port 8080
lumon ui --workspace /path/to/lumon-workspace
```

The server always binds to `127.0.0.1`, using the fixed default port `15778`.
Use `--port` to override it; `--port 0` selects an available local port.
An occupied port produces an error instead of silently changing the address.
The installed Wheel contains the compiled frontend, so Node is only needed
when developing or building the package.

## Changelog

Select the version number at the bottom of the sidebar, or the book icon when
the sidebar is collapsed. On narrow screens, select **Changelog** beside the
Lumon logo. Jump to a version or scroll
through the highlights. The date marks the first release in each series.

The Dashboard bundles these highlights for offline use. When a feature ships,
update the matching major.minor entry in `dashboard-ui/src/app/changelogEntries.ts`
in all three languages. Add an entry only for a new series.

## Workspace registry

Lumon keeps the machine-local Workspace list outside the Workspace directory:

```text
~/.lumon/
├── registry.toml
└── workspaces/
    └── <workspace-id>/
        └── config.toml
```

Set `LUMON_HOME` to use another user-state root, for example in tests. The
registry contains only Workspace IDs, names, paths, and registration times.
`lumon init` registers a successfully initialized Workspace automatically.
The Dashboard can explicitly register an existing Workspace; v1 does not scan
the home directory or any fixed directory.

On the onboarding page, use **Choose folder** to open the local native folder
selector and populate the Workspace path with an absolute path. Manual path
entry remains available as a fallback. The macOS build uses the system folder
selector; unsupported environments show an actionable error instead of
silently returning a browser-relative path.

The Workspace itself continues to contain:

```text
<workspace>/lumon/manifest.json
<workspace>/lumon/workspace.toml
```

The manifest identifies the Workspace. The Workspace TOML records Repository
metadata. User-level settings, including the Feishu Webhook URL, stay in the
corresponding profile and are not copied into the Workspace.

During onboarding, a GitHub CLI login can be used to search the official GitHub MCP
and select Repositories and branches. Each selection can independently participate
in Auto Scan and Auto Delivery. Manual Git URLs remain available for other hosts.
MCP-backed Repositories are registered without cloning; a checkout is created only
when a task needs a worktree. The Overview's Repository manager can connect existing
repositories and update automation scope without deleting checkouts or local changes.
Repository settings use an optimistic version check. Non-standard manually formatted
Workspace TOML is left untouched rather than rewritten by the manager.

Agent code questions prefer the selected GitHub MCP and the configured branch's
current commit. The MCP proxy exposes read tools only for selected Repositories, and
uses the existing `gh` login without saving its token. Local Git commands inherit a
GitHub credential helper only for the selected hosts; global Git settings are not
changed. Auto Scan and Auto Delivery still fetch and use isolated worktrees. Scope
is enforced at MCP reads, scan preparation, and Lumon's Delivery worktree command;
an unrestricted Agent shell is not an operating-system security boundary.

Manage registrations from the CLI:

```text
lumon workspace list
lumon workspace set-default <workspace-id-or-path>
lumon workspace set-default --clear
lumon workspace remove <workspace-id-or-path>
lumon workspace remove <workspace-id-or-path> --delete
```

`workspace remove` clears Agent's default when the target is selected, then
unregisters the Workspace and removes its user-level profile. It keeps the
Workspace directory unless `--delete` is supplied, and it asks for confirmation
before changing the registry or default selection.

## Export a local project

Select **Overview → Export workspace**. Leave the folder empty to download
`workspace.tar.gz`, or enter a folder on the Dashboard host. To omit Skills,
enter their IDs separated by commas. Select **Preview** after editing the
fields. Review the file list, especially removals, then select **Export to
folder** or **Download .tar.gz**. Each action checks the sources again.

The local API accepts JSON in POST requests under
`/api/workspaces/{workspace_id}/export`. All three routes accept optional
`include` and `exclude` arrays of Skill IDs.

| Route suffix | Request | Result |
| --- | --- | --- |
| `/preview` | Optional `output` directory | Safety check and lists of new, updated, removed and unchanged files |
| No suffix | Required `output` directory | Apply changes and return the file lists |
| `/archive` | Selection only | Download a gzip-compressed tar archive |

See [Export a local project](../README.md#export-a-local-project) for the
selection rules, security checks and Git workflow.

## Global Agent settings

**Settings → Agent** applies across all Workspaces. It controls the Agent,
Codex model and reasoning effort, default Workspace, Feishu App credentials,
and Langfuse Cloud observability.

Use **Shared default** to set the model and reasoning effort for new runs.
Agent, Auto Delivery, Auto Scan, Auto Test, and Workflows each have a row.
Set either field independently. For example, select a lower reasoning effort
for Auto Scan and leave its model on **Default** to follow future model changes.
Select **Default** in one field or use the row's reset button to restore both.
Click **Save** to apply the changes. All saved workflows use the Workflows row.

The default Workspace picker labels missing paths and invalid configurations
and disables those options. An unavailable saved default remains selected
until the user explicitly changes it; opening Settings never rewrites it.
The model picker loads `GET /api/agent/models` when the page opens. Its refresh
button queries the local Codex CLI's `model/list` catalog again without starting
an Agent turn or changing saved settings. Reasoning choices come from each
model's supported efforts. If a model change makes the current effort
unavailable, the picker selects that model's recommended effort. Refreshing
the catalog keeps your current selections.

The catalog depends on the installed Codex version and its account/provider
configuration, not a hard-coded Lumon model list. Refreshing does not upgrade
Codex or guarantee account access to every listed model. A saved model that is
absent from the catalog, or a failed catalog request, never overwrites the
current selection. Model discovery errors leave the rest of Settings usable.

The **MCP servers** panel lists effective Codex MCP configuration in the selected
Workspace. It can add HTTP or stdio servers, and enable, disable or remove
servers owned exclusively by the Codex user configuration. Other configuration
layers are read-only. User-level changes affect all Workspaces that use that
configuration and apply to newly started Codex processes. Changes use the current
configuration version to avoid overwriting concurrent edits; an unconfirmed write
requires checking the refreshed state. Credentials are not shown or accepted in
URLs; an HTTP bearer token can be referenced by environment variable name.
OAuth login remains a Codex CLI action (`codex mcp login <server-name>`).

The panel queries the Codex CLI and app-server without starting an Agent turn.
**Check tools** requests a server's catalog on demand. A configured server or
readable catalog is not proof of a live connection, and different Agent or
scheduled processes may have different environment variables and credentials.
The panel shows a concise, localized description for recognized official
implementations; on discovery, a server's own advertised description takes
precedence. Servers without either description are shown without invented text.

The Agent provider field also checks `GET /api/agent/codex-status` for **Codex CLI** updates.
When an update is available, it shows the installed version and **Update available**
badge inline with **codex** inside the provider field, leaving the model picker
without a separate CLI status line. Model descriptions, executable
paths, upgrade instructions, and extra update controls are omitted. No notice is
shown while checking, when the CLI is current, or when a check cannot complete.
The check uses Lumon's normal PATH resolver; a standalone installation can shadow
the newer app-bundled CLI. This is separate from Lumon package updates and never
installs software, changes models, or restarts jobs.

Release metadata comes from the official `@openai/codex` npm package's `latest`
endpoint without account credentials. Successful checks are cached for ten
minutes and failed checks for one minute. **Refresh models** bypasses that cache.
The installed version is always read again. Timeouts, invalid metadata, and
unavailable CLIs remain unknown/unavailable in the API without blocking model
choice or Settings. Prereleases ahead of the stable release do not prompt a downgrade.
After upgrading the CLI, refresh models; account/provider rollout can still
limit model availability.

The API returns credential presence flags and short prefix/suffix masks. New or
replacement secrets are accepted by the update endpoint but never returned in
full. Lumon saves them in `$LUMON_HOME/agent.toml` (normally
`~/.lumon/agent.toml`) with owner-only file mode `600`. Environment variables
`LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY` continue to override saved
Langfuse values.

Langfuse content capture is always enabled when observability is enabled. Lumon
redacts credentials client-side before sending prompt and response content, and
the Dashboard does not expose a content capture switch.

Agent and Langfuse each have a Save button inside their panel. Each button saves
only that panel's edits; unsaved edits in the other panel are preserved. Both
buttons are disabled while a save is pending to serialize updates to the shared
configuration. A failed save keeps the draft available for retry.

Saving a panel updates the on-disk configuration. Model and reasoning effort
changes apply automatically when the next request starts, including queued turns
and resumed conversations. Requests already in progress keep their original
settings. Other settings, including Feishu credentials, the default Workspace,
and Langfuse configuration, still require `lumon agent stop` followed by
`lumon agent start --background`.

## Agent conversation history

The **Status** column shows **Reply failed** when Feishu rejects an Agent reply.
Expand the row to see the execution result and the saved reply. **Resend reply**
sends that text to the original direct chat or group thread after checking the
original access grants. It does not start another Agent run. Only answers
accepted by Feishu enter the local conversation context.

**Delivery unknown** means Lumon cannot confirm delivery, including after a
timeout or a possible partial send. Check the chat before taking further action.
Lumon does not resend these replies. Older records without a delivery status
retain their original execution status and have no resend action.

The Agent conversation table includes a **Langfuse** column. **View trace** opens
that execution's private trace in a new tab; Langfuse project access is still
required. Lumon uses the SDK's `get_trace_url` and saves the credential-free URL
with the run, including running, failed and interrupted executions. Changing
the configured endpoint or project does not rewrite historical links.

Project discovery runs off the event loop with a two-second wait limit. Disabled
or unsampled traces and unavailable/invalid links show `—` and never fail the
conversation. Opening history does not query Langfuse, change trace visibility,
or migrate the database. Older runs without a saved mapping also show `—`;
their trace IDs cannot be inferred from Lumon's run IDs.

## Auto Delivery execution history

Available in Lumon 1.4.13.

Auto Delivery shows **Current progress** and **Delivery history** first.
**Scheduler activity** loads in the background. Continue and Delete stay
disabled until the first full history check finishes. Opening a row loads
its activity without requesting the history list again.

The page refreshes every three seconds. Each refresh checks local receipt
files for changes and reuses unchanged records in memory. The Dashboard shows
up to 50 Stories and 50 scheduler checks for the selected Workspace.
Running elapsed times tick locally every second without extra API requests.
The five stages in **Current progress** show time spent on the displayed attempt.
For a scheduled first attempt, **Check Stories** runs from the parent poll start
to the Story claim. Each subsequent stage starts when the Agent reports it.
Repeated visits to a stage add up, and **Handoff** includes publishing.
Resuming starts a new clock. Earlier stages skipped on that attempt show
`—`. For older receipts, the Dashboard uses recorded activity timestamps and
shows **Not recorded** when it cannot recover a duration.
Only a running Story's active stage shows a sweeping line and spinner; terminal
states stay static and retain their recorded duration. Reduced-motion preferences
disable both animations. The sweep indicates activity, not a completion percentage.
History is scoped to the selected Workspace and shows the Story with its Jira
link, start time, status, and elapsed time such as `12m13s`.
Titles omit the Jira-key prefix and truncate with their full text available on
hover. The Jira key appears in the metadata row below instead of the branch.
Table cells are vertically centered. A final Actions column
offers confirmed deletion of finished history entries. Active work cannot be
deleted. Deletion is Workspace-scoped and soft: `history-deleted.json` hides the
row from Dashboard history across reloads, but retains receipts, notifications,
activity, and duplicate-delivery protection. Jira tasks, code, branches and
worktrees are not deleted. Scheduler poll rows remain unchanged.
Verification, result, and the phase label beneath each history status are not
displayed in this table; persisted receipts and the progress/activity view are
unchanged.

Scheduler activity shows only start time, status, and elapsed time, without a
Result column or a count beside its heading. Status buttons still select a poll
for inspection in the progress/activity view.

Each scheduled poll saves an owner-only `poll.json` under `lumon/runs/<poll-id>`.
Claimed Stories keep the existing `run.json` receipt under their own run ID and
link to their parent with `poll_id`. No eligible Story is an idle poll, not a
successful development result. `activity.json` retains the latest 200 safe
phase/operation summaries. New command events include an expandable redacted command
preview (up to 1 KiB, with a truncation marker), operation ID and exit code.
Configured secrets, common credential/prompt arguments and heredoc bodies are
redacted before persistence; raw stdout/stderr are not stored. Older receipts
remain summary-only and cannot be backfilled from this history. Arbitrary embedded
private data cannot be reliably detected, so commands should never embed sensitive
documents or prompts directly.

The poll prompt tells the Agent to pass `--poll-id` to `lumon delivery start`,
report `implementation`, `verification`, and `handoff` with
`lumon delivery progress`, and record exactly one terminal outcome. A poll that
returns without closing its claimed Story is failed, not reported as completed.
Duplicate starts cannot overwrite a receipt. On failure, Lumon saves the Story
outcome before closing its poll. The initial request with `include_polls=false`
only reads history. At poll startup and on full refresh, Lumon checks running
Stories and polls beyond the visible list. Recovery requires both the Workspace
execution lock and the receipt lock. A refresh skips recovery if either is busy.

A running Story whose poll failed or lost its worker appears as **Interrupted**.
A stopped poll or a pending stop request leaves the Story **Stopped**.
If Lumon cannot verify the parent run, it shows a warning and leaves the Story
unchanged. Recovery only updates local records and leaves an unknown end time
unset. Use **Continue** to resume with the same branch, worktree and checkpoint.
The Agent must check remote commits and Jira activity before repeating a push
or transition. If their outcome is unclear, the Agent must wait for confirmation.

Configure issue eligibility in the Workspace Jira trigger query. Choose Jira
destinations under Auto Delivery. The built-in workflow handles execution.

## Workspace flows

### Overview system map

Overview shows the Workspace map first, followed by Token usage and Visual
environment. The map places the named Workspace at the center, with Capabilities
on the left, Workflows on the right, and Agent, Auto Scan, Auto Delivery and
Auto Test below. On narrow screens the connections run vertically.
The hub shows the Workspace name and repository count. Filters highlight each
group without hiding the others. Selecting a node opens its details, with an
action to navigate to the related settings or workflow; selecting either catalog
heading opens that catalog. These actions do not start jobs.
The Overview sidebar keeps the Automation panel but omits the Workspace details
section (full ID, creation date and initialization version).
It reads the existing catalog endpoints
on entry and every 15 seconds after the previous catalog request finishes, only
while Overview is mounted and the browser document is visible. Hiding the tab
pauses polling; returning to it refreshes immediately (or waits for an already
in-flight request). Leaving Overview removes the timer and visibility listener.
Catalog polling never starts jobs or reloads repository health and automation
settings; those still follow the existing Overview refresh behavior. Refreshing
Overview also reloads the catalogs. Background refreshes retain the current map;
a failed catalog keeps its last loaded entries with an unavailable indicator
until a later request succeeds. Enabled, disabled, invalid, loading and
unavailable catalog states stay distinct, including a partially unavailable map.
All registered documents remain visible, including unscheduled workflows, with
saved schedule state shown separately. Capability and workflow descriptions are
shown as plain text in their details rather than in each map row. Blank
descriptions show a localized placeholder; no summaries are invented. Common
weekday and minute-interval schedules are shown in local-language form; other
cron expressions remain unchanged, and details retain the saved expression.

Connections indicate Workspace membership, not workflow-to-workflow dependencies
or automatic triggers. Narrow screens stack the groups without diagram wires.
Auto Scan and Auto Delivery retain their separate built-in workflows. The map
shows saved configuration, not process health or verified capability credentials.

The separate **Visual environment** panel reports passive iOS, Android, local Web
browser and Docker prerequisites from the same inspector used by Agent prompts.
It shows tool readiness without displaying runtime status or a verification footer.
Check details are question-mark popovers. **Check environment** refreshes the report
without starting devices or installing dependencies. See
[visual verification](visual-verification.md) for the checks and their limits.
Switching Workspaces discards stale catalog responses. The map supports English,
Simplified Chinese, Traditional Chinese, keyboard navigation and narrow screens.

The Overview **Automation** panel also lists the selected Workspace's saved
workflow schedules, alongside Auto Delivery and Auto Scan. Each row shows the
workflow name, effective enabled/disabled state and cron expression in the local
timezone. Selecting a row opens that workflow and its schedule settings in
**Workflows**. Returning to Overview reloads the saved schedules.

The selected Workflow's schedule controls are integrated into the top of its
Markdown panel, above Preview/Edit content, so long documents cannot hide the
scheduling option. The switch shows the schedule state without a duplicate status
badge. Schedule and Markdown changes retain separate Save actions and draft guards;
editing only the schedule does not enable the Markdown Save button.

**Run now** executes the selected saved Workflow without enabling or changing its
schedule. Disabled, invalid and unsaved Workflow documents cannot be started.
The button shows execution in progress and reports actual completion or failure;
manual and scheduled runs share the same exclusion lock. The schedule's two
explanatory paragraphs are no longer shown. Running a Workflow executes its saved
instructions, including any configured external actions or notifications.

Workflows without a saved schedule, deleted workflows and invalid Markdown files
are omitted. Saved disabled schedules remain visible; a disabled workflow never
appears enabled even when its saved schedule flag is still set. This is a
read-only configuration summary, not a check of launchd job health, and does not
install, reload or start any jobs.

The **Flows** page edits Markdown files under the selected Workspace's
`lumon/flows/` directory. The list shows enabled and disabled valid flows as
well as validation errors for files that Agent will ignore. The editor supports
creating, updating, and deleting flow files. **New flow** starts with a design
template; Workspaces do not receive a product-specific flow during initialization.

The Dashboard and Agent use the same files, so saving a flow does not require a
second synchronization step. Agent receives only each enabled flow's ID, brief,
and relative file path in its initial prompt. It reads the full Markdown body
after selecting a flow. A resumed Codex session receives a
fresh brief list on every turn, so Dashboard edits are picked up without
restarting the Agent.

## Environment checks

Open **Settings → General** to check Git, GitHub CLI, Codex CLI and the optional
Lark CLI. Select **Check again** after installing a tool or signing in. The
check leaves unsaved settings intact.

## Feishu Webhook

In **Settings → General**, use **Feishu Webhook** to control notifications
for the workspace. You can save an HTTPS webhook URL or test a draft URL
without saving it.

The API returns only whether a URL is configured and a display-safe masked
value that keeps the URL structure plus a short token prefix and suffix. The
profile file is created with owner-only permissions.

## Auto Delivery

Set the shared Jira Cloud site and exact project key in **Settings → General → Jira**.
**Test connection** checks project access through the configured TWG CLI
without saving the values. Saving the connection applies it to Auto Delivery
and Auto Test. Existing profiles use their previous connections until the
shared connection is saved.

The **Auto Delivery** panel has its own enable switch and Save button. Use it to
configure the following fields.

- **Trigger conditions (JQL)** select Stories in the configured project.
  Use the actual status IDs behind the board column.
- **Jira statuses** select three distinct board destinations for start,
  completion and blockers. Lumon saves the underlying status names. Leave all
  three blank to keep the issue status unchanged. Changing the Jira project
  clears these selections. The Agent verifies moves and preserves the Flag.
- **Test platforms** are shared across General, Auto Delivery and Auto Test.
  Changes saved in any of these tabs update the same environments, commands
  and accounts. Delivery sees only its enabled repositories. The Agent gets
  account references and redacted notes. A local driver resolves the selected
  account and command in memory. A changed profile requires a fresh selection.
  Use a suitable test account, preferring the first one when equivalent.
- The built-in workflow handles eligibility, isolation, verification, publication
  and reporting. A Technical Plan is optional. Report mock and real checks separately.
- **Feishu notifications** are on by default for new and existing workspaces.
  Turn the switch off and save to mute delivery messages without changing Auto Scan.
- **Schedule expression** uses five numeric cron fields. The default is `*/5 * * * *`.
- **Code submission policy** defaults to a local handoff with uncommitted changes.
  You can also push a feature branch, open a PR, or push a fast-forward update
  directly to the target branch. Leave the target or PR base blank to use each
  repository's registered branch.

Click the question-mark button beside a field label to open a floating
tooltip without shifting the form layout. Click again, click outside, or press
Escape to close it. Moving focus away, scrolling or resizing also closes it.
Tooltips stay inside the viewport and are not clipped by the panel. Help controls
do not change or save Workspace settings.

When enabled on macOS, saving its timing settings installs or updates an owner-level
LaunchAgent named `com.lumon.delivery.<workspace-id>`. Each scheduled run
executes `lumon delivery poll`. Under the existing Workspace lock, it performs a
read-only Jira search through the authenticated local TWG CLI (no Codex turn).
Lumon keeps a private SQLite index of Story keys and active polls. It builds
the index from JSON receipts on first use and rebuilds it after an interrupted
write. A hidden Story still counts as claimed. A scheduled claim checks the
index again before creating a receipt.

With at most one prior Story, Lumon can exclude its key in JQL. For larger
histories, Lumon checks the first 50 matches in the configured order against
the local index. If that page is full and has no new Story, a second search
advances through matching keys in ascending order. The next poll starts with
the configured order again. The saved JQL never changes. On a large backlog,
a match beyond the first page can take several polls to reach.

Each poll verifies at most one potential retry. Lumon skips unchanged cards
and remembers a negative verification for up to one hour at the same Jira
update timestamp. A changed revision, receipt or query triggers a fresh
check. A failed check does not enter the cache. The search position moves
before verification so that one slow card cannot block the rest.

### Continue and stop a Delivery

Continue keeps the same logical run ID and isolated worktrees. It archives the
previous receipt as `attempt-N.json`, increments the attempt, refreshes Workspace
instructions/capabilities, and compares saved HEAD/diff fingerprints before reusing
verification. Source changes invalidate the saved verification summary. Old receipts
without a saved Agent session start a new session with the checkpoint; otherwise
the original Codex session is resumed. Only an explicit missing-session preflight
error (before any execution events) falls back to a fresh session and checkpoint;
other errors stop safely, never authorizing repeated external effects. Activity is still bounded; attempt
receipts and checkpoints are durable separately from its 200-entry window.

The Dashboard's **Stop** requests cancellation from the owning worker. **Stopping**
remains visible until the Agent and its process-group children have exited; only
then is the receipt marked **Stopped**. Already completed external actions are not
rolled back. Executions started by an older Lumon version cannot acknowledge this
protocol, so they do not offer a misleading Stop button. Only one execution can
hold the Workspace lock; stale attempt numbers and duplicate starts are rejected.
Shutting down the Dashboard also interrupts continuations owned by that Dashboard.

Feishu lifecycle notifications are deduplicated by delivery, attempt and event.
Continuation sends **Delivery Resumed**, and subsequent outcome notifications
include the attempt number. Repeating a successful notification within the same
attempt does not send another message. Legacy unscoped notification receipts count
only for attempt 1 and remain intact. This does not change the single final
successful Jira result comment policy below.

Without Dashboard, use the current receipt's attempt number:

```sh
lumon delivery resume --workspace /path/to/workspace --run-id delivery-KEY-123 --attempt 1
lumon delivery stop --workspace /path/to/workspace --run-id delivery-KEY-123 --attempt 2
```

Jira re-entry is checked during the existing schedule, without a Codex turn.
It requires Failed/Blocked/Stopped, a complete status changelog with a newer
non-app-account status transition after that attempt finished, and a current
match to the full saved JQL (including any Flag/sprint gates). For a Blocked
delivery, the poll also requires a new human comment or reply after the latest update to the
blocker comment. If the comment is missing or still dates from an older attempt,
the attempt's finish time sets the cutoff. The Agent receives the candidate reply
IDs and checks the reply in context. If the Story owner or an authorized reviewer
changes only the verification method, the Agent
uses that decision for the Story. The JQL must contain
an explicit `status = ...` or `status in (...)` entry gate; status-less queries
remain manual-resume-only. Merely editing a card, keeping it in Ready for Dev,
or reusing an old transition does not resume it. Completed deliveries are never
automatically reopened. Incomplete/denied history fails closed. A legacy receipt
without a terminal timestamp requires manual continuation.
The consumed changelog ID is retained, so that event cannot start another attempt.
Jira cannot distinguish a UI drag from an API write using the same human account;
the built-in workflow forbids the Agent from moving a card back to entry
conditions to authorize its own retry. Fully daemonized/reparented or remote jobs
need explicit capability cleanup; Stop does not undo external effects.

New blocker entries and final results use the issue's language, including the
Chinese script. For mixed-language issues, the Agent starts with the description
and acceptance criteria, then checks the title, recent human discussion and
project language. This also applies to resumed runs. Lumon markers stay unchanged.

The Agent uses TWG to keep one Jira blocker comment per Delivery. It appends the
failed action and next step for each Blocked attempt in the Story's language.
If a run has several older blocker comments, it continues the most recent one.
The operator can reply on the Story and move it back to the configured entry
status, such as **Ready for Dev**. The next eligible poll continues the same
worktree and Delivery receipt. The Agent reconciles the
attempt's marker before retrying a comment write and saves the verified comment ID.
Failures to publish the comment stay in the local Blocked receipt.

The Agent writes one final Jira result comment per successful Delivery. Failed,
stopped and rework outcomes stay in the local receipt. It uses TWG to look up the
saved comment and stable marker, write text-only results, and verify the saved result.
For UI changes, the Agent captures one to three redacted screenshots and a short
recording of the interaction. If recording is unavailable, it annotates sequential
screenshots and explains the limitation. It verifies the saved artifacts before
removing only newly created, exclusively owned virtual devices, including on a
blocker or graceful stop. It records baseline and cleanup in device-cleanup.json.
A forced interruption can leave resources for manual review or reconciliation.
For authorized visual evidence, it confirms a native insertion route before writing.
If TWG lacks native insertion, the Agent inserts the images in the authorized Jira
editor. Static email previews need screenshots only. It verifies native image nodes
with TWG before completing the handoff. If it cannot embed the images, it retains the
files and records the handoff blocker. On resume, it repairs the same result comment
and reconciles ambiguous writes before retrying.

An empty check records an idle poll. The activity shows when another batch
remains. Denied, malformed and timed-out searches record a failure. Discovery
has a 30-second budget and starts no Codex turn when it finds no work.
The disabled switch prevents both Jira queries and Agent execution.

Only a new candidate starts a bounded Agent turn with the Workspace's flows and
capabilities, the selected Story and a snapshot of the saved publishing policy.
Before claiming, the Agent must re-read that Story's eligibility, preserve its
Flag and block unclear requirements rather than inventing them. It must not
repeat a backlog scan. The saved publishing policy applies to this Story only.
Development stays in isolated `lumon/delivery-<Story-key>` worktrees, including
direct mode, without changing registered checkouts or unrelated edits.
For each relevant Repository, the Agent prepares the configured remote branch with
`lumon workspace prepare-repository <name> --task <Story-key> --mode delivery --json`.
The result records the fetched commit and worktree, using the saved target/base
override when set or the Repository branch otherwise. When an existing Delivery
worktree is clean and can fast-forward, preparation moves it to the fetched commit.
The result reports whether the fast-forward was attempted and completed. If local
changes or divergent commits need reconciliation, the Agent handles them in the
task worktree and repeats affected checks. Existing files and commits are preserved.
Published modes require validation, scoped commits, remote read-back and, for PR
mode, a verified PR link. Direct mode never force pushes. If the target moves, the
Agent fetches and integrates it before retrying the normal push. Auto Delivery
verifies the configured push or PR and leaves automatic deployments to repository
automation. Auto-merges, releases and manually triggered
deployment jobs are outside the publishing mode. Missing tools or credentials fail/block
instead of triggering automatic credential repair.

The delivery commands handle Feishu notifications when a run starts, completes,
fails, or is blocked. Each event checks both the shared webhook in General and
**Feishu notifications** in Auto Delivery. You can set this preference while the shared
webhook is off. Saving only this preference leaves the schedule and any active
Jira check in place. No notification instructions are needed in the prompt.

Enabling Auto Delivery requires a Jira site and trigger query. Legacy delivery
instructions are ignored and removed the next time settings are saved. Before
running the updated workflow, select any required Jira destinations and review
the shared test platforms. Lumon does not infer transitions from prose.
Editing only the query, destinations or submission policy does not reload the job or
interrupt active work. The next poll loads the saved settings. If the delivery
rules change during a Jira check, Lumon stops the check before starting an agent.

The scheduler currently supports interval expressions such as `*/5 * * * *`
and fixed minute/hour expressions such as `0 9 * * 1-5`. The LaunchAgent and
poll lock are owner-only; credentials are never placed in the schedule or poll
output.

## Auto Scan history

The **Settings** page has a separate Workspace-scoped **Auto Scan** panel for its
enable switch, review lookback (1–365 days), five-field cron schedule and
**Create Jira Bugs in the active sprint** switch. Each automation panel saves independently and preserves drafts in the
other Settings panels. Leaving Settings or switching Workspaces requires confirmation
when any panel has unsaved edits.

New Workspaces start with Jira Bug creation off. Configure the site and project in
**Jira** settings to turn it on. After a complete review and report, Lumon checks
for an existing Bug for each confirmed new finding. It creates a Bug in the active
sprint on the project's Scrum board and reads it back to confirm the sprint.
When Jira returns no active sprint or more than one, the scan reports the problem.
[The Jira Bug template](auto-scan-jira-template.md) describes the card format.

Lumon loads known legacy Jira Bug hooks as the new switch and carries forward a
verified site, project and board ID when present. Other legacy Auto Scan prompts
are retired. The next settings save writes the switch and target without the
old prompt. The switch is checked after report generation and can be saved
without restarting the scheduled job.

The **Auto Scan** page is an execution/history view, with the manual scan action,
and a **Current progress** panel that prioritizes a running scan, otherwise the
latest scan. The animated diagram shows code review, report generation, optional
Jira publication and **Send Feishu notification**. It tracks recorded stages
without estimating percentages or progress per repository.
The last step shows a check mark
only when the webhook reports success. Skipped and failed sends appear separately
from the scan result. A question mark means the run has no recorded notification
result. The elapsed timer updates every second while running and freezes on
completion. Partial and failed scans retain their warning or error state.
Visible pages poll every three seconds during a scan or pending manual start,
and every fifteen seconds when idle to discover scheduled/external starts;
hidden/unmounted pages do not poll. Refresh reloads history without starting a
scan, and Run scan now is disabled while a scan is already running.
Recorded failure reasons appear expanded below Current progress, while scan
history retains one row per run. Failed or incomplete scans
without recorded reasons show an explicit unavailable-reason message.
The history retains
one **Scan history** heading, finding counts by
severity (High, Medium, Low in every interface language), and elapsed time as minutes and seconds, such as
`15m34s`. Empty findings and unfinished durations display a dash.
HTML report links display the report directly in a new tab rather than opening
a download dialog. PDF report links retain their download behavior.
An **All issues** panel follows the history, independently of its pagination.
It includes findings from every available scan receipt, keeps the latest record
for each Repository/issue ID, and leaves untracked findings separate. All, Open
(including in-progress, PR-open and reopened), Resolved and Ignored (including
historical `IGNORE` states) filters
show the latest recorded recheck or triage state, not live runtime verification.
Expand **View detail** for location,
impact, trigger, root cause, code, suggestion and source scan; safe
HTTP(S) PR links remain available. Content is plain text, not executable HTML.
An **Ignore** action, after confirmation, saves a Workspace-local triage marker
under `lumon/runs/scans/.ignored/`. The issue remains visible in All and Ignored,
and leaves the Open filter. The marker applies to the same Repository/issue ID
in other receipts, including future scans; untracked findings are occurrence-local.
The scan Agent compares new candidates with all history semantically using root
cause, trigger and affected code paths, including ignored identities. It also
compares non-ignored historical issues for differently worded duplicates.
IDs are storage references, not semantic similarity rules. Agent may omit a
confirmed duplicate candidate from `findings` while reporting its association in
`issue_matches`. Validated same-repository associations are retained; history displays one
canonical issue, inheriting any member's manual ignore choice. Only unmatched new
findings contribute to new report counts, notifications and Jira publication.
Historical receipts, reports, notifications and Jira records remain unchanged.
Each scan also requires a fresh configured-branch assessment for every non-ignored
known issue, including resolved issues and issues outside the discovery lookback.
Before the review, Lumon fetches each configured branch in parallel and prepares
isolated read-only-intended worktrees at the fetched commits. The run records these
baselines in `repository-baselines.json`. An unavailable Repository is excluded
from review and reported; if all are unavailable, no review Agent is started.
Lumon fetches the configured scan window into a separate Git history, then fetches
the preceding baseline when needed. A branch without recent commits is still
reviewed at its latest revision. If history cannot cover the window, the result is
incomplete rather than silently reporting full coverage. The existing checkout and
other worktrees keep their original Git history.
Historical freshness claims for another commit are rejected. Clean scan worktrees
are removed afterward; modified or unsafe ones are preserved and recorded.
The Dashboard can stop a running manual or scheduled scan. It cancels the Agent,
records the stopped state after cleanup, and skips the remaining hooks and Feishu
notification. Repository preparation or report export already in progress finishes first;
completed external actions are not undone. Scans started before this feature cannot
be stopped from the Dashboard.
Ignored issues are identity references only: they do not require repair rechecks,
and missing or unsolicited assessments for them do not make a scan incomplete.
An equivalent new candidate stays ignored and is excluded from new-finding hooks.
Evidence-backed fixes update history to Resolved; recurrence reopens resolved
issues, while ignored triage remains ignored. Missing, stale, wrong-branch or
contradictory assessments remain unverified and make the scan incomplete; they
never imply a fix. Only complete scans can publish Jira Bugs. These gates
validate evidence structure and consistency, not the factual truth of Agent reasoning.
Pending saves prevent double submissions; failures leave the issue unchanged and
allow retry. This does not import the old project's separate issue registry or
add resolve/restore actions. Loading failures are not presented as zero issues.
The **Auto Delivery**, **Auto Scan** and **Auto Test** product names stay in English
in every interface language. The Auto Delivery page shows live progress, Story
history and scheduler activity. Use Settings to configure Auto Delivery.

## Repository freshness for Agent work

Feishu Agent and scheduled Flows can prepare only the Repositories their current
task needs with `lumon workspace prepare-repository <name> --task <task-key>
--mode read --json`; use `--mode work` for changes. This fetches the registered
branch without updating the canonical checkout and returns a pinned revision and
worktree path. Fetch failure never falls back to a stale checkout. Reusing an
existing worktree preserves its files and reports whether it contains the latest
fetched revision. A clean Delivery worktree can fast-forward as described above.
The commit is current at fetch time; a remote can move again
while the task is running. Existing local-change inspection remains available
when explicitly requested. Normal chat and steering do not fetch all Repositories.
For history questions, `--history-days <N>` prepares the requested window and
reports whether it was covered. Read worktrees use a separate date-bounded Git
history; work and delivery worktrees deepen their existing history as needed.
This does not automatically fetch submodules.
The Agent must invoke this command; no MCP server is required.

## Built-in automation workflows

The built-in rules are separate packaged documents, not Dashboard-editable settings:

- [Auto Scan workflow](../src/lumon/agents/agent/templates/auto_scan.md)
- [Auto Delivery workflow](../src/lumon/agents/agent/templates/auto_delivery.md)

The runtime renders these documents using the saved review lookback, run paths,
poll IDs and Auto Delivery triggers. Auto Scan's window comes from `lookback_days`. The old
`workflow_description` profile/API field is retained for compatibility and preserved
by partial updates, but it is no longer displayed, edited or used as review instructions.
The built-in
workflow documents are not Workspace library entries and are not exposed in Dashboard.

Opening scan history or starting the next scan reconciles abandoned `running`
receipts under the same exclusive Workspace scan lock. If a scan still holds the
lock, history leaves it untouched. Abandoned runs become failed with an interruption
reason; existing findings and artifacts are preserved. An unknown interruption
time remains unknown, so elapsed time displays a dash. Recovery never restarts
reviews, publishes to Jira, sends Webhooks, or reloads schedules.

Focus styles are shared globally: text fields, dropdowns, and Markdown editors
use a graphite border and a single soft ring. Keyboard-focused buttons, links,
switches, and scroll regions use a visible graphite outline. Focus is immediate,
and high-contrast mode uses the system highlight color.

## Build the frontend

From the repository root:

```text
npm --prefix dashboard-ui ci
npm --prefix dashboard-ui run typecheck
npm --prefix dashboard-ui run test
npm --prefix dashboard-ui run build
```

The build writes static assets to
`src/lumon/dashboard/static/`. GitHub Actions runs this build before `uv
build`, so the release Wheel is self-contained and does not require Node at
runtime.

## Dashboard header

Use the palette to choose from seven primary colors. Orange is the default.
The browser remembers your selection across Workspaces. Use the Workspace
menu to switch Workspaces or add one.

### Interface language

The Dashboard supports English, Simplified Chinese, and Traditional Chinese.
Use the language selector in the top bar, or in the onboarding card before a
Workspace has been registered. The selected language is stored in the current
browser's local preferences and applies to the Dashboard UI, status messages,
confirmation prompts, and date formatting; it is not Workspace business
configuration.


## Local retention

Run `lumon cleanup` to preview maintenance of user state. Use
`lumon cleanup --workspace-id <UUID>` to preview one registered Workspace.
Each command prints counts. Add `--apply` to remove eligible data permanently.
The command checks ownership and worker locks again. If a step fails, preview
again before retrying. The command does not contact Jira.

| Scope | Retention |
| --- | --- |
| Delivery | Keep the latest 50 standalone idle polls. Each new idle poll removes up to 64 older ones. Workspace cleanup processes the remaining backlog and trims activity logs of completed Stories after 90 days. Story receipts, attempts, notifications and checkpoints stay available. |
| Auto Scan | Remove reports of successful scans after 90 days. Keep findings, triage and review history. |
| Auto Test | After 90 days remove recorded evidence and logs of completed tests with confirmed Jira publication and Done transition, including reset archives. Keep receipts and unfinished publication data. |
| Workflow | Retain the latest 50 finished drafts per workflow and all drafts from the last 90 days. Keep running receipts. |
| Profiles | After 30 days remove unregistered UUID directories only if empty or containing exactly the generated default profile. A valid registry is required. |
| Logs and cache | Remove scheduler logs, Codex model cache, shell snapshots and Codex TUI logs after 30 days. Keep the last 1 MiB of newer scheduler logs larger than 8 MiB. Workspace Agent error logs expire after 90 days. |
| Agent | After 180 days compact request payloads and diagnostics of detached, inactive sessions. Keep chat history, event IDs, pending requests and write controls. SQLite can reuse the freed space. |

Auto Scan and Workflow use ephemeral Codex sessions. Delivery and chat keep
resumable sessions. Cleanup leaves native Codex sessions, credentials,
repositories, worktrees and files of unknown ownership in place.
