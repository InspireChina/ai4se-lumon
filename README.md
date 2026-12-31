# Lumon

Lumon is a command-line tool and local Dashboard for managing engineering
Workspaces. Use it to connect GitHub repositories, run Workflows, schedule
Auto Scan and Auto Delivery, and work with the Agent in Feishu.

## Install from GitHub

Download stable packages from [Lumon Releases](https://github.com/InspireChina/ai4se-lumon/releases).
GitHub Actions also retains CI build artifacts.

For a one-command Shell installation, use the installer in
`packaging/install.sh`. It does not use uv; it creates an isolated Python 3.12
virtual environment and installs Lumon with pip, including the Langfuse Cloud
SDK used by Agent observability. When no version is provided, the installer
resolves the latest stable GitHub Release and verifies the Wheel with its
`SHA256SUMS` file. A specific version can still be pinned explicitly.
On a private repository, provide `LUMON_GITHUB_TOKEN` or use an SSH-accessible
repository. The matching uninstaller is `packaging/uninstall.sh`.

For the public repository, install the latest stable Release with:

```text
curl -fsSL https://raw.githubusercontent.com/InspireChina/ai4se-lumon/main/packaging/install.sh | bash
```

To pin a version, append the installer argument after `bash -s --`:

```text
curl -fsSL https://raw.githubusercontent.com/InspireChina/ai4se-lumon/main/packaging/install.sh | bash -s -- --version v2.1.5
```

The installer does not modify a Workspace or remove global Skills. To remove
the Shell installation later, run:

```text
curl -fsSL https://raw.githubusercontent.com/InspireChina/ai4se-lumon/main/packaging/uninstall.sh | bash
```

After a newer GitHub Release is published, a Shell-installed CLI can update
itself with:

```text
lumon update
lumon update --check
```

Lumon v2.1.6 and later use the organization repository by default. If you have
v2.1.5 or earlier, select the organization repository for the first update:

```text
lumon update --repository InspireChina/ai4se-lumon
```

For a private repository, provide `LUMON_GITHUB_TOKEN` in the process
environment when checking or applying an update. Tokens are never written to
the Workspace or command output. Existing installations made with uv retain
their uv-based update path.

Pushes to `main` or `release` run CI and upload a build artifact. A version tag
such as `v2.1.6` also publishes a wheel, source distribution, and checksums under
GitHub Releases.

## Initialize a Workspace

```text
lumon init /path/to/lumon-workspace
```

With one or more code Repositories, repeat `--repository`:

```text
lumon init /path/to/lumon-workspace \
  --repository git@github.com:example/product.git \
  --repository git@github.com:example/backend.git
```

In an interactive terminal, Lumon checks Git, Codex and optional tools.
The Dashboard also accepts an empty Workspace. You can paste Git URLs (one
per line), use the GitHub picker, or add repositories later in Repositories.
When a compatible GitHub CLI has an active login, the default picker lists
hosts, organizations, repositories and branches as numbered choices. Select
repositories by number, then choose their target branches and Auto Scan /
Auto Delivery scopes. These repositories are bound to the Workspace GitHub
MCP; checkout and worktree creation stay on demand.

Decline the MCP picker to add Git URLs manually. When no GitHub login is
available, Lumon shows installation or login guidance before this fallback.
Manual URLs are collected one at a time; an empty URL ends the collection.
In a non-interactive process, or with `--json`, omission means an intentionally
empty Workspace.
Repository names are derived from the URLs, and credentials must come from the
system Git SSH agent or credential helper rather than the URL itself.

For each manual Git URL, Lumon probes `main` first and otherwise uses the
remote's advertised default branch. It records the actual branch, URL, and
`repos/<name>` path in `lumon/workspace.toml`. A matching existing Git
checkout is reused without fetch, reset, checkout, or deletion. A different
remote or an existing non-Git directory is rejected. Initialization is
transactional: newly cloned repositories and newly installed Skills are
removed if the operation fails.

When Agent is already configured and the initialized Workspace is the only
registered Workspace, `lumon init` selects it as Agent's default automatically.
When multiple Workspaces are registered, initialization leaves the existing
default unchanged.

Initialization creates the Workspace skeleton, including a local `AGENTS.md`,
and installs the bundled `lumon-story-planning` and
`lumon-technical-planning` Skills when they do not already exist in
`~/.agents/skills/`. Existing Skill directories are left unchanged. Re-running
the command is safe and does not initialize Git or create a commit. Skills are
global Agent instructions; `AGENTS.md` contains rules specific to this
Workspace.

In the Dashboard, **Skills** lists the skills Codex discovers for the selected
Workspace. Switches apply to future Agent and automation runs in that Workspace;
they do not change Codex's shared settings. Skills disabled in Codex remain
disabled. A resumed conversation may still contain earlier skill instructions.

Initialization creates Workspace metadata; it does not start Agent or automation.
The Dashboard completion screen shows missing dependencies and Agent settings.
`lumon doctor` checks CLI dependencies and logins; `lumon agent doctor` also
checks Agent configuration. Neither command starts a model turn.
Optional checks do not block initialization. In JSON, `ok` (doctor) and
`ready` (Dashboard setup) cover required checks. `all_ready` includes optional tools.

| Feature | Optional prerequisite |
| --- | --- |
| GitHub picker | GitHub CLI with an active login |
| Auto Delivery, Auto Test and Auto Scan Jira bug creation | TWG sign-in and a Jira site and project in Settings → General |
| Auto Scan PDF | An executable Chrome, Chromium or compatible browser |
| Auto Delivery email preview | Playwright Chromium |
| Web Auto Test | Codex CLI with Computer Use or a browser automation tool |

Follow the commands in Environment checks and select **Check again**. Browser
checks locate executables. Auto Test checks the Agent login and registered repositories.
Use **Preview JQL** in Auto Delivery or Auto Test to query the saved Workspace
project with the current draft. It shows up to five keys and redacted summaries.
Preview does not save settings, filter out previously claimed issues or start a run.

Useful commands:

```text
lumon --help
lumon help
lumon --version
lumon doctor [--workspace /path/to/lumon-workspace]
lumon init /path/to/lumon-workspace --dry-run
lumon init /path/to/lumon-workspace --json
lumon workspace list
lumon workspace set-default <workspace-id-or-path>
lumon workspace remove <workspace-id-or-path>
lumon ui --no-open
```

Workspace registrations are managed outside the Workspace directory. Use
`lumon workspace list` to find a Workspace ID, then
`lumon workspace set-default <workspace-id-or-path>` when Agent has more than
one registered Workspace. Use `lumon workspace set-default --clear` to remove
the default selection without removing a Workspace. `lumon workspace remove
<workspace-id-or-path>` clears Agent's default when the target is selected, then
removes the registry entry and its user-level profile while keeping the
Workspace files; add `--delete` to permanently delete the Workspace directory
and its cloned Repositories, and use `--yes` to skip the confirmation prompt.

## Export a local project

Use a registered Workspace ID or the path of an initialized Workspace. Choose
a separate directory for the team Git repository. Preview the changes first.

```sh
lumon workspace export ./workspace --output ./team --dry-run --json
lumon workspace export ./workspace --output ./team --archive ./team.tar.gz
```

Use either destination or both. The [Dashboard](docs/dashboard.md#export-a-local-project)
can also preview, write or download the project. Lumon does not run Git commands
or start an agent during export.

Enabled Flows and Capabilities become `.agents/skills/<id>/SKILL.md`. Add
`export = false` to a document's TOML frontmatter to keep it on the server.
The default is `true`. Repeat `--include <id>` to select a subset or
`--exclude <id>` to omit individual Skills. Exclusions take precedence.
An explicit selection cannot enable a disabled or private document. Resolve
duplicate IDs across the two catalogs before exporting both.

The project includes local rules, repository names, branches and MCP identifiers,
a short README and shared tools from `bin/` and `scripts/`. It omits checkouts,
runtime data, user profiles, key files, caches and links. Each selected text
file must be UTF-8. A suspected credential, webhook URL, private key or personal
home path stops the export before any file is written. Fix the reported file
or exclude the affected Skill. Review the diff for project-specific secrets
and instructions that still require server access.

Keep `.workspace-export.json` in Git. It records relative file names and content
hashes so a later export can update files and remove obsolete ones. Lumon stops
on a conflicting team file or local edit. Keep team additions in separate files.
The archive contains only the checked export. Team members can clone or pull the
repository and open its root in their coding agent without a Lumon server. They
must provide their own credentials and any tools the Skills require.

## Dashboard

Start the local Dashboard with:

```text
lumon ui
```

Lumon opens the browser at the fixed local address `http://127.0.0.1:15778`.
Use `lumon ui --port 8080` to choose another port, or `--port 0` to select an
available port. If the requested port is occupied, Lumon reports an error
instead of switching ports. Use `lumon ui --no-open` to skip opening the browser.
The Dashboard can initialize a new Workspace, add an existing initialized
Workspace, switch between registered Workspaces, inspect Repository health,
configure the current Workspace's Feishu Webhook, edit Workspace flows, and
manage the global Agent settings, including its Codex model and Langfuse
Cloud telemetry.

The **Agent** page shows a compact, read-only table of locally recorded Feishu
executions for the selected Workspace: input/output summaries, user, source,
status and duration (for example `12m13s`). Filter group or direct messages and
search by Feishu user/chat/thread ID. Each row is one execution, not a complete
transcript; previews are masked and limited to 240 characters. Expand either
input/output cell to load the full, masked message pair on demand; outputs use
safe Markdown rendering. Source types use distinct group/direct message tags.
Group and user names are resolved using the configured Feishu app and cached for
up to five minutes. Source shows the message-type tag and, for group chats, the
group name; personal names and IDs appear only in User. Unavailable user names
fall back to sender IDs; lookups never change conversation data or app permissions.
Running executions and invalid historical timestamps show no duration. Opening the page does not
resume sessions or change jobs, and does not backfill Feishu history. Internal
prompts and provider diagnostics are not exposed. Agent and Langfuse configuration
is under **Settings**, clearly marked as global across Workspaces; Webhook settings
remain Workspace-specific. Old Chat history URLs open the Agent page.

The machine-local registry and Workspace profiles live under `~/.lumon/`:

```text
~/.lumon/
├── registry.toml
└── workspaces/<workspace-id>/config.toml
```

The profile is per user and per Workspace. Webhook URLs are not written to
the Workspace repository, returned by the Dashboard API, or included in
Lumon logs. Existing Workspace directories are not discovered by scanning;
add them explicitly from the onboarding page or with `lumon ui --workspace`.

Use [Auto Test](docs/auto-test.md) to run Jira acceptance cases against approved
QA builds. Read the results in Jira comments and inspect recordings in the Dashboard.

## Agent

Agent is the local Workspace Agent. It listens for Feishu messages over the
official WebSocket Channel SDK, handles private messages and group messages
that explicitly mention the Agent, and runs the user's request through the
configured local Agent CLI in the Workspace. Codex is the only supported
provider today; Agent depends on a provider-neutral runner contract so another
CLI can be added without changing message handling, Workspace context, or
persistence. It sends short progress messages and a final answer back to the
same chat thread.

With the planning Skills enabled, ask the Feishu Agent to draft a Story or
write a Technical Plan. Request edits in the same thread. Each time, the
Agent posts a short summary and the complete updated draft as Markdown in
the chat. Long drafts continue across messages in the same thread. The planning
instructions require approval of the latest draft and its destination before
writing to Jira. See [Planning in Feishu](docs/agent.md#在飞书中规划-story-和技术方案).

Configure and inspect it with:

```text
lumon agent configure
lumon agent codex-login
lumon agent doctor
lumon agent start
```

Run `lumon agent codex-login` once to sign in to the Agent’s dedicated Codex
profile. Use `lumon agent start --background`, `lumon agent status`, and
`lumon agent stop` for a detached local process. Agent is deliberately not
started by `lumon ui`.

Messages added while the same conversation is running are sent through Codex's
native `turn/steer`, rather than waiting for the next request. Direct chats and
group Threads remain isolated. Explicit stop/publication-hold instructions such
as `先不要 commit／push`, `don't push`, or `/pause` interrupt the active turn and
continue in a read-only, network-disabled shell sandbox. The hold survives
restarts; use `/resume` explicitly to restore the original execution permissions.
Already completed external operations cannot be undone by steering. Scheduled
Auto Scan and Auto Delivery jobs are separate and are not controlled by these
chat messages. See [Agent steering](docs/agent.md#即時-steering-與暫停) for details.

Agent configuration is kept separately from Workspace settings in
`~/.lumon/agent.toml` (or `$LUMON_HOME/agent.toml`) and its SQLite state is in
`~/.lumon/agent.sqlite3`. The App Secret and Dashboard-saved Langfuse
credentials are stored in the owner-only `600` configuration file. Dashboard
responses expose only short prefix/suffix masks; full credentials never appear
in CLI output, logs, or Feishu replies.
Agent uses Codex CLI model `gpt-5.6-luna` with `max` reasoning effort by default.
The `agent_model` and `agent_reasoning_effort` fields in `agent.toml` can be
edited to choose another supported model and effort; `lumon agent doctor`
shows the selected pair. Existing `codex_model` files are read for compatibility
and normalized when they are next saved.
Agent's packaged templates are kept together under
`lumon/agents/agent/templates/`, including `SOUL.md` and the Workspace Prompt
template. A user-owned SOUL override can be placed at
`~/.lumon/agents/agent/templates/SOUL.md` and is never overwritten
automatically. See [docs/agent.md](docs/agent.md) for the Feishu
application setup, Langfuse Cloud pilot configuration, and the full local
verification flow.

Codex execution is a reusable tool under `lumon/tools/codex.py`, not exclusive to
the Agent. Agent adds its conversational progress and final-text policy in
its own runner; future flows such as Auto Scan can call the same tool and use
only the execution status or file events.

## Workspace flows

Each Workspace stores user-editable flows as Markdown files under
`lumon/flows/`. The Dashboard's **Workflows** page edits those files directly and
reports invalid frontmatter without loading invalid flows into Agent's prompt.
New Workspaces include two editable workflows. Existing Workspaces receive them
once when you open **Workflows**, use the Feishu Agent or run a planning workflow.

| Workflow | Workspace file | Referenced Skill |
| --- | --- | --- |
| Story Planning | `lumon/flows/lumon-story-planning.md` | `lumon-story-planning` |
| Technical Planning | `lumon/flows/lumon-technical-planning.md` | `lumon-technical-planning` |

Use **Markdown** to change the steps for this workspace. The `planning_skill`
field selects the installed Skill. Editing, disabling or deleting a workflow leaves
the Skill and other workspaces unchanged. Lumon preserves existing files and
custom IDs. Keep `lumon/flows/.planning-workflows-v1` with the workspace so
renamed or deleted workflows stay that way.

Enable both the workflow and its Skill for planning in Feishu. **Run now** and
scheduled runs use the saved workflow and have no chat context. The Agent is
instructed to draft only the task assigned to that workflow in the workspace
instructions, stop if no task is assigned and leave Jira unchanged. New schedules
are off by default. Disabling a Skill in the Dashboard pauses dependent schedules.

The flow frontmatter provides the bounded ID and brief Agent uses for semantic
selection:

```markdown
---
id = "my-flow"
name = "My flow"
enabled = true
brief = "Describe the user request this flow handles."
---
```

The Markdown body contains the complete process and output contract. Agent
decides whether a flow applies from its ID and brief, then reads at most one
selected flow's full Markdown detail. Workspace-specific flows, such as a test
case generation flow, belong in the target Workspace rather than in the Lumon
package. See
[`docs/agent.md`](docs/agent.md) for routing and marker details.

Agent keeps conversation state in explicit SQLite tables. A direct Feishu chat
uses one durable Session regardless of reply-thread metadata; a group Feishu
Thread uses its own Session. The Session stores the native Codex thread ID, so
a restart does not break the conversation. The first turn sends and stores the
complete bootstrap Prompt in `runs.prompt_text`; later turns call
`codex exec resume <session-id>` and send only the new user message. The later
`prompt_text` value is therefore the actual incremental input, while the first
Run retains the full Agent, Workspace, history, and user context used to
establish the native Codex Session. If the native Session is lost or the
Workspace changes, Lumon clears the binding and starts a new bootstrap on the
next message instead of automatically retrying the failed request. Prompts are
never written to logs, CLI output, or Feishu replies, but they may contain
Workspace-sensitive context; protect the owner-only `600` SQLite file
accordingly.
