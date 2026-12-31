"""Compile portable instructions and shared tools from one Workspace."""

from __future__ import annotations

import json
import re
import shlex
import stat
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

from lumon.capabilities.catalog import CapabilityCatalog
from lumon.errors import InvalidInputError, PreflightError
from lumon.flows.catalog import FlowCatalog
from lumon.workspace.config import WorkspaceConfig, load_workspace_config
from lumon.workspace.export_files import ExportFile, WorkspaceExport
from lumon.workspace.export_safety import check_path, check_text, excluded_name
from lumon.workspace.layout import WorkspaceLayout
from lumon.workspace.manifest import load_manifest
from lumon.workspace.model import RepositoryRecord


@dataclass(frozen=True, slots=True)
class _Skill:
    identifier: str
    source: str
    brief: str
    body: str

    @property
    def path(self) -> str:
        return f".agents/skills/{self.identifier}/SKILL.md"


def build_workspace_export(
    workspace: Path,
    *,
    workspace_id: UUID | None = None,
    include: tuple[str, ...] = (),
    exclude: tuple[str, ...] = (),
) -> WorkspaceExport:
    """Build everything before accessing a destination. Never load user settings."""

    try:
        layout = WorkspaceLayout.from_root(workspace)
    except (ValueError, RuntimeError, OSError) as exc:
        raise InvalidInputError("Invalid Workspace path.") from exc
    try:
        config = _configuration(layout, workspace_id)
        skills = _skills(layout.root, include, exclude)
        links = {
            str(Path(skill.source).with_name(f"{skill.identifier}.md")): skill.path
            for skill in skills
        }
        links.update({skill.source: skill.path for skill in skills})
        tools = _tools(layout.root)
        rules = _project_rules(layout, links)
        files = (
            ExportFile("AGENTS.md", _agents(config, rules, skills, tools, links).encode()),
            ExportFile("README.md", _readme(config.name, tools).encode()),
            *(_compile(skill, links) for skill in skills),
            *tools,
        )
        return WorkspaceExport(layout.root, files)
    except OSError as exc:
        raise PreflightError("Cannot read Workspace export sources.") from exc


def _configuration(layout: WorkspaceLayout, expected_id: UUID | None) -> WorkspaceConfig:
    for path in (layout.control_dir, layout.manifest, layout.workspace_config):
        if path.is_symlink():
            raise PreflightError("Workspace metadata must not use symbolic links.")
    try:
        manifest = load_manifest(layout.manifest)
        config = load_workspace_config(layout.workspace_config)
    except PreflightError as exc:
        raise PreflightError("Invalid Workspace manifest or configuration.") from exc
    if expected_id is not None and manifest.workspace_id != expected_id:
        raise PreflightError("Workspace registration does not match its manifest.")
    if config.name != manifest.name:
        raise PreflightError("Workspace name does not match its manifest.")
    return config


def _skills(root: Path, include: tuple[str, ...], exclude: tuple[str, ...]) -> tuple[_Skill, ...]:
    flows = FlowCatalog(root).discover()
    capabilities = CapabilityCatalog(root).discover()
    for problem in (*flows.diagnostics, *capabilities.diagnostics):
        path = problem.path.relative_to(root).as_posix()
        check_path(path)
        raise PreflightError(f"{path}: invalid Workspace document. Repair it before export.")
    candidates = [
        _Skill(item.flow_id, item.path.as_posix(), item.brief, item.body)
        for item in flows.enabled
        if item.export
    ]
    candidates.extend(
        _Skill(item.capability_id, item.path.as_posix(), item.brief, item.body)
        for item in capabilities.enabled
        if item.export
    )
    if set(include) - {item.identifier for item in candidates}:
        raise InvalidInputError("An included ID is missing, disabled or marked export = false.")
    selected: dict[str, _Skill] = {}
    for skill in candidates:
        if skill.identifier in exclude or (include and skill.identifier not in include):
            continue
        check_path(skill.path)
        check_path(skill.source)
        check_text(skill.source, skill.brief)
        if skill.identifier in selected:
            raise PreflightError(f"Flow and Capability share Skill ID {skill.identifier}.")
        selected[skill.identifier] = skill
    return tuple(selected[name] for name in sorted(selected))


_REFERENCE = re.compile(
    r"(?P<link>\[[^\]\n]*\]\()?(?:\./)?(?P<path>lumon/(?:flows|capabilities)/"
    r"[^/`\n<>\"']+?\.md)(?P<anchor>#[\w-]+)?(?(link)\))"
)


def _references(body: str, links: dict[str, str], *, nested: bool) -> str:
    def replace(match: re.Match[str]) -> str:
        target = links.get(match["path"])
        label = match["link"]
        if target is None:
            return (label[1:-2] if label else Path(match["path"]).stem) + " (not exported)"
        if label and nested:
            target = "../" + target.removeprefix(".agents/skills/")
        target += match["anchor"] or ""
        return f"{label}{target})" if label else target

    return _REFERENCE.sub(replace, body)


def _compile(skill: _Skill, links: dict[str, str]) -> ExportFile:
    check_text(skill.source, skill.body)
    body = _references(skill.body, links, nested=True)
    # JSON double-quoted scalars also preserve YAML punctuation and boolean-like IDs.
    name = json.dumps(skill.identifier)
    description = json.dumps(_references(skill.brief, links, nested=False), ensure_ascii=False)
    markdown = f"---\nname: {name}\ndescription: {description}\n---\n\n{body}\n"
    return ExportFile(skill.path, markdown.encode())


_SERVER_RULE = re.compile(
    r"lumon/(?:manifest\.json|workspace\.toml|runs|logs|artifacts|tmp|worktrees|<task-key>)|"
    r"lumon/(?:flows|capabilities)/[`\s]|"
    r"lumon (?:server|workspace prepare-repository|agent|dashboard)|"
    r"(?:feishu|lark)[ -]?(?:agent|bot|messages?)|[飞飛][书書]\s*(?:agent|[机機]器人|消息|訊息)|"
    r"webhook|auto (?:scan|delivery|test)|(?:cron|launchd)\b|"
    r"^#{1,6}\s+(?:feishu|lark|[飞飛][书書]|server[- ]only|scheduling)\s*$|"
    r"\bschedules?\b|scheduled (?:tasks?|runs?|jobs?)|定[时時](?:任[务務]|執行|执行)|排程|"
    r"全局 Agent Skill|canonical checkout|[私群]聊.*Thread",
    re.IGNORECASE,
)


def _project_rules(layout: WorkspaceLayout, links: dict[str, str]) -> str:
    path = layout.agents_instructions
    if path.is_symlink() or not path.is_file():
        raise PreflightError("AGENTS.md must be a regular file.")
    try:
        instructions = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise PreflightError("AGENTS.md: invalid UTF-8.") from exc
    check_text("AGENTS.md", instructions)
    return _references(_local_rules(instructions), links, nested=False)


def _local_rules(instructions: str) -> str:
    lines: list[str] = []
    skip_depth = 0
    for line in instructions.splitlines():
        heading = re.match(r"^(#{1,6})\s+", line)
        if heading and len(heading[1]) <= skip_depth:
            skip_depth = 0
        if skip_depth:
            continue
        if _SERVER_RULE.search(line):
            if heading:
                skip_depth = len(heading[1])
            continue
        if line.strip() in {"# Lumon Workspace", "## Workspace 结构", "## Workspace 結構"}:
            continue
        lines.append(line)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines).strip())


def _repository_slug(record: RepositoryRecord) -> str:
    """Only allow a repository path, never a URL, userinfo, query or fragment."""

    try:
        remote = urlsplit(record.url)
    except ValueError:
        return record.name
    if remote.scheme in {"https", "http", "ssh", "git", "git+ssh"} and remote.hostname:
        path = remote.path
    else:
        scp = re.fullmatch(r"(?:[\w.-]+@)?[\w.-]+:([^?#]+)(?:[?#].*)?", record.url)
        if not scp:
            return record.name
        path = scp[1]
    slug = "/".join(path.strip("/").removesuffix(".git").split("/")[-2:])
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", slug):
        return record.name
    return slug


def _agents(
    config: WorkspaceConfig,
    rules: str,
    skills: tuple[_Skill, ...],
    tools: tuple[ExportFile, ...],
    links: dict[str, str],
) -> str:
    lines = [f"# {config.name}", "", "Keep credentials outside this repository.", "", rules]
    if config.repositories:
        lines += [
            "",
            "## Repositories",
            "",
            "| Name | Branch | MCP | Repository |",
            "| --- | --- | --- | --- |",
        ]
        for record in config.repositories:
            slug = _repository_slug(record)
            lines.append(
                f"| `{record.name}` | `{record.branch}` | {record.mcp_server or '—'} | `{slug}` |"
            )
    if skills:
        lines += ["", "## Skills", "", "Read the matching Skill before starting a task.", ""]
        for skill in skills:
            brief = _references(skill.brief, links, nested=False)
            lines.append(f"- [{skill.identifier}]({skill.path}) — {brief}")
    if tools:
        lines += ["", "## Tools", ""]
        lines.extend(f"- `{item.path}`" for item in tools)
    return "\n".join(lines).strip() + "\n"


def _readme(name: str, tools: tuple[ExportFile, ...]) -> str:
    lines = [
        f"# {name}",
        "",
        "Clone this repository with `git clone <team-repository-url>` and open its root.",
        "Run `git pull` in an existing clone to get updates.",
        "",
    ]
    checks = [command for item in tools if (command := _check_command(item))]
    if checks:
        lines += ["Check your local tools before you start.", "", "```sh", *checks, "```", ""]
    lines += [
        "Open the folder in Codex CLI, Claude Code, Cursor or Antigravity.",
        "Ask the agent to read `AGENTS.md` and the linked `SKILL.md` for your task.",
        "Use your own repository access and local credentials. Keep secrets out of Git.",
    ]
    return "\n".join(lines) + "\n"


def _check_command(item: ExportFile) -> str | None:
    path = Path(item.path)
    if path.parent != Path("bin") or not re.search(
        r"(?:^|[-_])(?:doctor|health(?:[-_]?check)?|check(?:[-_]?env)?|preflight)$",
        path.stem,
        re.I,
    ):
        return None
    command = shlex.quote("./" + item.path)
    if item.mode & 0o111:
        return command
    interpreter = {".sh": "sh", ".py": "python3", ".js": "node"}.get(path.suffix)
    return f"{interpreter} {command}" if interpreter else None


def _tools(root: Path) -> tuple[ExportFile, ...]:
    files: list[ExportFile] = []
    for name in ("bin", "scripts"):
        directory = root / name
        if directory.is_symlink() or not directory.is_dir():
            continue
        for parent, dirs, names in directory.walk(on_error=_walk_error):
            dirs[:] = sorted(part for part in dirs if not excluded_name(part))
            for part in sorted(names):
                path = parent / part
                if excluded_name(part):
                    continue
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
                    continue
                mode = 0o755 if info.st_mode & 0o111 else 0o644
                relative = path.relative_to(root).as_posix()
                files.append(ExportFile(relative, path.read_bytes(), mode))
    return tuple(files)


def _walk_error(error: OSError) -> None:
    raise error
