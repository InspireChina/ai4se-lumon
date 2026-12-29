"""Typed, user-level configuration for one Lumon Workspace."""

from __future__ import annotations

import json
import re
import tomllib
from collections.abc import Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import Self, cast
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import tomli_w
from cryptography.fernet import Fernet, InvalidToken
from pydantic import SecretStr, ValidationError, model_validator

from lumon.auto_test.config import (
    JIRA_PROJECT_KEY_PATTERN,
    PLATFORM_CREDENTIALS_STORAGE,
    AutoTestPlatformSettings,
    AutoTestSettings,
    JiraStatusName,
    LoginProfile,
    PlatformEnvironment,
    PlatformProfile,
    SavedLoginProfile,
    SettingsModel,
    jira_status_matches,
)
from lumon.errors import InvalidInputError, PreflightError
from lumon.tools.feishu_webhook import validate_webhook_url
from lumon.tools.storage import atomic_write, transaction
from lumon.workspace.registry import UserStateLayout

SETTINGS_SCHEMA_VERSION = 1
DEFAULT_AUTO_DELIVERY_SCHEDULE = "*/5 * * * *"
DEFAULT_AUTO_SCAN_SCHEDULE = "0 12 * * 1-5"
DEFAULT_FLOW_SCHEDULE = "0 8 * * *"
DEFAULT_AUTO_SCAN_DESCRIPTION = (
    "Review recent repository changes for confirmed production-impacting bugs. "
    "Keep the review evidence-based and report-only."
)
_LEGACY_SCAN_JIRA_PROMPT = (
    "after this auto scan finishes its read-only review and generates a report, "
    "create jira bug cards for confirmed findings from this run only."
)
_LEGACY_SCAN_JIRA_TARGET = re.compile(
    r"\btarget:\s*project\s+([A-Z][A-Z0-9_]{1,63})\s+on\s+([a-z0-9-]+\.atlassian\.net)\b",
    re.IGNORECASE,
)
_LEGACY_SCAN_JIRA_BOARD = re.compile(r"(?:\bboard ID|--board-id)\s+([1-9][0-9]{0,9})\b", re.I)
_UNSUPPORTED_PROMPT_CHARACTERS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_FLOW_ID_PATTERN = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}\Z")
_CRON_FIELD_PATTERN = re.compile(
    r"(?:\*|\*/[1-9][0-9]*|[0-9]+(?:-[0-9]+)?(?:,[0-9]+(?:-[0-9]+)?)*)\Z"
)


@dataclass(frozen=True, slots=True)
class FeishuWebhookSettings:
    """The v1 Feishu Webhook settings for one Workspace."""

    enabled: bool = False
    url: str | None = None


@dataclass(frozen=True, slots=True)
class JiraSettings:
    site: str
    project: str


class DeliveryPublishMode(StrEnum):
    """The Workspace's explicit authorization for publishing delivered code."""

    LOCAL = "local"
    BRANCH = "branch"
    PR = "pr"
    DIRECT = "direct"


class DeliveryStatuses(SettingsModel):
    """Workflow destinations selected from the Workspace Jira board."""

    start: JiraStatusName
    done: JiraStatusName
    blocked: JiraStatusName

    @model_validator(mode="after")
    def distinct(self) -> Self:
        names = {" ".join(name.split()).casefold() for name in self.targets}
        if len(names) != 3:
            raise ValueError("Choose three distinct Jira statuses.")
        return self

    @property
    def targets(self) -> tuple[str, str, str]:
        return self.start, self.done, self.blocked


@dataclass(frozen=True, slots=True)
class AutoDeliverySettings:
    """Workspace permission for automated Story delivery."""

    enabled: bool = False
    statuses: DeliveryStatuses | None = None
    schedule_expression: str = DEFAULT_AUTO_DELIVERY_SCHEDULE
    jira_site: str = ""
    trigger_jql: str = ""
    publish_mode: DeliveryPublishMode = DeliveryPublishMode.LOCAL
    target_branch: str = ""
    jira_project: str = ""
    feishu_notifications: bool = True

    def same_execution_policy(self, other: AutoDeliverySettings) -> bool:
        """Notifications are checked at each event and do not affect Story selection."""
        return replace(self, feishu_notifications=other.feishu_notifications) == other


@dataclass(frozen=True, slots=True)
class AutoScanSettings:
    """Workspace configuration for code review and optional Jira Bug creation."""

    enabled: bool = False
    lookback_days: int = 7
    create_jira_bugs: bool = False
    jira_board_id: int | None = None
    schedule_expression: str = DEFAULT_AUTO_SCAN_SCHEDULE
    # Retained for old profiles; runtime review rules live in the packaged workflow.
    workflow_description: str = DEFAULT_AUTO_SCAN_DESCRIPTION


@dataclass(frozen=True, slots=True)
class FlowScheduleSettings:
    """Machine-local schedule for one Workspace flow."""

    flow_id: str
    enabled: bool = False
    schedule_expression: str = DEFAULT_FLOW_SCHEDULE
    skill_backed: bool = False


@dataclass(frozen=True, slots=True)
class WorkspaceSettings:
    """All typed, mutable settings owned by one Workspace profile."""

    workspace_id: UUID
    feishu_webhook: FeishuWebhookSettings = FeishuWebhookSettings()
    auto_delivery: AutoDeliverySettings = AutoDeliverySettings()
    auto_scan: AutoScanSettings = AutoScanSettings()
    flow_schedules: tuple[FlowScheduleSettings, ...] = ()
    auto_test: AutoTestSettings = AutoTestSettings()
    jira: JiraSettings | None = None

    def with_jira(self, jira: JiraSettings) -> WorkspaceSettings:
        return replace(
            self,
            jira=jira,
            auto_delivery=replace(
                self.auto_delivery, jira_site=jira.site, jira_project=jira.project
            ),
            auto_test=self.auto_test.model_copy(
                update={"jira_site": jira.site, "jira_project": jira.project}
            ),
        )


class WorkspaceSettingsStore:
    """Read and atomically update per-Workspace TOML profiles."""

    def __init__(self, state_root: Path | None = None) -> None:
        self.layout = UserStateLayout.from_root(state_root)

    def path_for(self, workspace_id: UUID) -> Path:
        """Return the user-level configuration path for one Workspace."""

        return self.layout.profile(workspace_id)

    def _test_platforms_path(self, workspace_id: UUID) -> Path:
        return self.path_for(workspace_id).with_name("auto-test-platforms.json")

    def load_test_platforms(self, workspace_id: UUID) -> AutoTestPlatformSettings:
        """Read platform definitions independently of the runner settings."""

        path = self._test_platforms_path(workspace_id)
        try:
            content = path.read_bytes()
            if content.startswith(b"lumon:v1:"):
                cipher = Fernet(path.with_suffix(".key").read_bytes())
                content = cipher.decrypt(content.removeprefix(b"lumon:v1:"))
            return AutoTestPlatformSettings.model_validate_json(content)
        except FileNotFoundError as exc:
            if not path.exists():
                return AutoTestPlatformSettings()
            raise PreflightError("Restore the missing Auto Test platform key.") from exc
        except (OSError, ValueError, InvalidToken) as exc:
            raise PreflightError(f"Unable to read Auto Test platforms: {path}") from exc

    def prepare_test_platforms_update(
        self, workspace_id: UUID, platforms: tuple[PlatformProfile, ...] | None
    ) -> AutoTestPlatformSettings:
        if platforms is None:
            return AutoTestPlatformSettings()
        if any(profile.needs_startup_url for profile in platforms):
            raise InvalidInputError(
                "Set an App URL for each Web environment with a startup command."
            )
        urls: dict[tuple[str, str, str, str, str], SecretStr] = {}
        saved: dict[UUID, SecretStr] = {}
        for profile in self.load_test_platforms(workspace_id).platforms or ():
            for environment in profile.environments:
                if environment.fetch_url:
                    urls[_fetch_identity(profile, environment)] = environment.fetch_url
                for account in environment.accounts:
                    if (
                        isinstance(account, SavedLoginProfile)
                        and account.credential_id
                        and account.password
                    ):
                        saved[account.credential_id] = account.password

        updated: list[PlatformProfile] = []
        for profile in platforms:
            environments: list[PlatformEnvironment] = []
            for environment in profile.environments:
                accounts = tuple(
                    _with_saved_password(account, saved) for account in environment.accounts
                )
                fetch = environment.fetch_url
                if fetch and fetch.get_secret_value() == "**********":
                    fetch = urls.get(_fetch_identity(profile, environment))
                    if not fetch:
                        raise InvalidInputError("Enter the Fetch URL for this platform again.")
                environments.append(
                    environment.model_copy(update={"accounts": accounts, "fetch_url": fetch})
                )
            updated.append(profile.model_copy(update={"environments": tuple(environments)}))
        return AutoTestPlatformSettings(platforms=tuple(updated))

    def save_test_platforms(self, workspace_id: UUID, settings: AutoTestPlatformSettings) -> None:
        """Save platform definitions without changing the runner's profile."""

        with self.locked(workspace_id):
            path = self._test_platforms_path(workspace_id)
            try:
                if settings.platforms is None:
                    path.unlink(missing_ok=True)
                    path.with_suffix(".key").unlink(missing_ok=True)
                    return
                path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            except OSError as exc:
                raise PreflightError(f"Unable to save Auto Test platforms: {path}") from exc
            for directory in (self.layout.root, self.layout.profiles, path.parent):
                _secure_directory(directory)
            content = settings.model_dump_json(context=PLATFORM_CREDENTIALS_STORAGE).encode()
            key = path.with_suffix(".key")
            encrypt = any(env.fetch_url for p in settings.platforms for env in p.environments)
            try:
                if encrypt:
                    if not key.exists():
                        atomic_write(key, Fernet.generate_key())
                    content = b"lumon:v1:" + Fernet(key.read_bytes()).encrypt(content)
                atomic_write(path, content, mode=0o600)
                if not encrypt:
                    key.unlink(missing_ok=True)
            except (OSError, ValueError) as exc:
                raise PreflightError("Unable to save the Auto Test platform profile.") from exc

    def load(self, workspace_id: UUID) -> WorkspaceSettings:
        """Load a profile, returning safe defaults when it has not been created."""

        path = self.path_for(workspace_id)
        if not path.exists():
            return WorkspaceSettings(workspace_id)
        try:
            payload = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
            raise PreflightError(f"Unable to read Workspace settings: {path}") from exc
        return _parse_settings(payload, path, workspace_id)

    def locked(self, workspace_id: UUID) -> AbstractContextManager[bool]:
        # Reuse existing lock files. A cleanup of thousands of legacy profiles
        # must not leave thousands of new, permanent locks in their place.
        directory = self.layout.root / "locks"
        legacy = directory / f"settings-{workspace_id}.lock"
        if legacy.exists():
            return transaction(legacy)
        return transaction(directory / f"settings-bucket-{workspace_id.hex[:2]}.lock")

    def ensure(self, workspace_id: UUID) -> WorkspaceSettings:
        """Create a default profile only when the Workspace has no profile yet."""

        with self.locked(workspace_id):
            path = self.path_for(workspace_id)
            if path.exists():
                _secure_file(path)
                return self.load(workspace_id)
            settings = WorkspaceSettings(workspace_id)
            self.save(settings)
            return settings

    def save(self, settings: WorkspaceSettings) -> None:
        """Validate and atomically write one profile with owner-only permissions."""

        if settings.jira is not None:
            settings = settings.with_jira(
                validate_jira_settings(settings.jira.site, settings.jira.project)
            )
        if settings.feishu_webhook.url is not None:
            validate_webhook_url(settings.feishu_webhook.url)
        _validate_auto_delivery(settings.auto_delivery)
        _validate_auto_scan(settings.auto_scan)
        if settings.auto_scan.create_jira_bugs and settings.jira is None:
            raise InvalidInputError(
                "Configure the Jira site and project before enabling Jira Bugs."
            )
        _validate_flow_schedules(settings.flow_schedules)
        validate_auto_test_settings(settings.auto_test)
        with self.locked(settings.workspace_id):
            path = self.path_for(settings.workspace_id)
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise PreflightError(
                    f"Unable to create Lumon Workspace profile directory: {path.parent}"
                ) from exc
            _secure_directory(self.layout.root)
            _secure_directory(self.layout.profiles)
            _secure_directory(path.parent)
            atomic_write(path, _render(settings).encode("utf-8"), mode=0o600)

    def is_default_profile(self, workspace_id: UUID) -> bool:
        """Exact bytes only. Parsing could silently discard unknown secret fields."""
        path = self.path_for(workspace_id)
        expected = _render(WorkspaceSettings(workspace_id)).encode()
        return (
            path.resolve() == path
            and path.is_file()
            and path.stat().st_size == len(expected)
            and path.read_bytes() == expected
        )

    def remove(self, workspace_id: UUID) -> None:
        """Remove one user-level profile and any empty profile directories."""

        with self.locked(workspace_id):
            path = self.path_for(workspace_id)
            try:
                path.unlink(missing_ok=True)
                path.with_name("skills.json").unlink(missing_ok=True)
                platforms = self._test_platforms_path(workspace_id)
                platforms.unlink(missing_ok=True)
                platforms.with_suffix(".key").unlink(missing_ok=True)
                if path.parent.is_dir() and not any(path.parent.iterdir()):
                    path.parent.rmdir()
                if self.layout.profiles.is_dir() and not any(self.layout.profiles.iterdir()):
                    self.layout.profiles.rmdir()
            except OSError as exc:
                raise PreflightError(f"Unable to remove Workspace settings: {path}") from exc

    def raw_snapshot(self, workspace_id: UUID) -> bytes | None:
        """Capture one profile's exact bytes for a surrounding transaction."""

        path = self.path_for(workspace_id)
        if not path.exists():
            return None
        try:
            return path.read_bytes()
        except OSError as exc:
            raise PreflightError(f"Unable to snapshot Workspace settings: {path}") from exc

    def restore_raw(self, workspace_id: UUID, snapshot: bytes | None) -> None:
        """Restore or remove one profile after a failed transaction."""

        with self.locked(workspace_id):
            path = self.path_for(workspace_id)
            if snapshot is None:
                try:
                    path.unlink(missing_ok=True)
                except OSError as exc:
                    raise PreflightError(f"Unable to roll back Workspace settings: {path}") from exc
                return
            atomic_write(path, snapshot, mode=0o600)


def _fetch_identity(
    profile: PlatformProfile, environment: PlatformEnvironment
) -> tuple[str, str, str, str, str]:
    return profile.name, profile.repository, profile.platform, environment.name, environment.kind


def _with_saved_password(account: LoginProfile, saved: Mapping[UUID, SecretStr]) -> LoginProfile:
    if not isinstance(account, SavedLoginProfile):
        return account
    if account.password is not None:
        return account.model_copy(update={"credential_id": uuid4()})
    if account.credential_id is None:
        return account
    password = saved.get(account.credential_id)
    if password is None:
        raise InvalidInputError("The saved password is unavailable. Enter it again.")
    return account.model_copy(update={"password": password})


def masked_webhook_url(url: str | None) -> str | None:
    """Return a URL with the Webhook token's middle portion masked."""

    if not url:
        return None
    parsed = urlsplit(url)
    host = parsed.hostname or "configured"
    path = parsed.path or "/"
    last_slash = path.rfind("/")
    token = path[last_slash + 1 :]
    if token:
        path = f"{path[: last_slash + 1]}{_mask_middle(token)}"
    return f"{parsed.scheme}://{host}{path}"


def masked_secret(value: str | None) -> str | None:
    """Return a credential with only a short prefix and suffix visible."""

    return _mask_middle(value) if value else None


def _mask_middle(value: str) -> str:
    """Keep a short prefix and suffix while masking the value's middle."""

    if len(value) <= 2:
        return "*" * len(value)
    visible = 1 if len(value) <= 8 else 4
    middle_length = len(value) - (visible * 2)
    return f"{value[:visible]}{'*' * middle_length}{value[-visible:]}"


def _migrate_scan_jira(
    settings: WorkspaceSettings, auto_scan: Mapping[str, object]
) -> WorkspaceSettings:
    """Apply explicit legacy Jira Bug settings when loading an old profile."""

    if auto_scan.get("create_jira_bugs") is False:
        return settings
    try:
        hooks = _normalize_hook_instructions(
            auto_scan.get("trigger_hooks", ()), label="Legacy Auto Scan instructions"
        )
    except InvalidInputError:
        return settings
    jira_hooks = tuple(hook for hook in hooks if _is_legacy_scan_jira_hook(hook))
    if not jira_hooks:
        return settings

    targets = {
        (host.lower(), project.upper())
        for hook in jira_hooks
        for project, host in _LEGACY_SCAN_JIRA_TARGET.findall(hook)
    }
    if len(targets) > 1:
        return settings
    target = settings.jira
    if targets:
        try:
            target = validate_jira_settings(*next(iter(targets)))
        except InvalidInputError:
            return settings
    elif target is None:
        target = _legacy_scan_jira_target(settings)
    if target is None or (settings.jira is not None and settings.jira != target):
        return settings
    if not _matches_legacy_jira_targets(settings, target):
        return settings

    boards = {int(board) for hook in jira_hooks for board in _LEGACY_SCAN_JIRA_BOARD.findall(hook)}
    if len(boards) > 1:
        return settings
    migrated = replace(
        settings.auto_scan,
        create_jira_bugs=True,
        jira_board_id=settings.auto_scan.jira_board_id or next(iter(boards), None),
    )
    return replace(settings.with_jira(target), auto_scan=migrated)


def _is_legacy_scan_jira_hook(hook: str) -> bool:
    normalized = " ".join(hook.lower().split())
    return normalized.startswith(_LEGACY_SCAN_JIRA_PROMPT) or normalized.rstrip(".") in {
        "twg.create_bug",
        "jira.create_bug",
        "create jira bugs",
        "create verified jira bugs after the report",
    }


def _matches_legacy_jira_targets(settings: WorkspaceSettings, target: JiraSettings) -> bool:
    # A migrated shared destination must not redirect another automation.
    return all(
        site in {"", target.site} and project in {"", target.project}
        for site, project in (
            (settings.auto_delivery.jira_site, settings.auto_delivery.jira_project),
            (settings.auto_test.jira_site, settings.auto_test.jira_project),
        )
    )


def _legacy_scan_jira_target(settings: WorkspaceSettings) -> JiraSettings | None:
    for site, project in (
        (settings.auto_delivery.jira_site, settings.auto_delivery.jira_project),
        (settings.auto_test.jira_site, settings.auto_test.jira_project),
    ):
        if site and project:
            try:
                return validate_jira_settings(site, project)
            except InvalidInputError:
                return None
    return None


def _parse_settings(
    payload: dict[str, object], source: Path, workspace_id: UUID
) -> WorkspaceSettings:
    schema_version = payload.get("schema_version")
    raw_id = payload.get("workspace_id")
    if (
        not isinstance(schema_version, int)
        or isinstance(schema_version, bool)
        or schema_version != SETTINGS_SCHEMA_VERSION
    ):
        raise PreflightError(f"Unsupported Workspace settings schema: {source}")
    if not isinstance(raw_id, str) or raw_id != str(workspace_id):
        raise PreflightError(f"Workspace settings ID does not match its profile: {source}")

    raw_feishu = payload.get("feishu", {})
    if not isinstance(raw_feishu, dict):
        raise PreflightError(f"Invalid Feishu settings: {source}")
    raw_webhook = cast(dict[str, object], raw_feishu).get("webhook", {})
    if not isinstance(raw_webhook, dict):
        raise PreflightError(f"Invalid Feishu Webhook settings: {source}")
    webhook = cast(dict[str, object], raw_webhook)
    enabled = webhook.get("enabled", False)
    url = webhook.get("url")
    if not isinstance(enabled, bool):
        raise PreflightError(f"Invalid Feishu Webhook enabled value: {source}")
    if url is not None and (not isinstance(url, str) or not url.strip()):
        raise PreflightError(f"Invalid Feishu Webhook URL value: {source}")
    if isinstance(url, str):
        try:
            validate_webhook_url(url)
        except InvalidInputError as exc:
            raise PreflightError(f"Invalid Feishu Webhook URL value: {source}") from exc
    raw_auto_delivery = payload.get("auto_delivery", {})
    if not isinstance(raw_auto_delivery, dict):
        raise PreflightError(f"Invalid Auto Delivery settings: {source}")
    auto_delivery = cast(dict[str, object], raw_auto_delivery)
    auto_delivery_enabled = auto_delivery.get("enabled", False)
    if not isinstance(auto_delivery_enabled, bool):
        raise PreflightError(f"Invalid Auto Delivery enabled value: {source}")
    delivery_notifications = auto_delivery.get("feishu_notifications", True)
    if not isinstance(delivery_notifications, bool):
        raise PreflightError(f"Invalid Auto Delivery Feishu notifications value: {source}")
    try:
        statuses = (
            DeliveryStatuses.model_validate(auto_delivery["statuses"])
            if "statuses" in auto_delivery
            else None
        )
        schedule_expression = validate_schedule_expression(
            auto_delivery.get("schedule_expression", DEFAULT_AUTO_DELIVERY_SCHEDULE)
        )
        jira_site = validate_delivery_jira_site(auto_delivery.get("jira_site", ""))
        trigger_jql = validate_delivery_jql(auto_delivery.get("trigger_jql", ""))
        raw_publish_mode = auto_delivery.get("publish_mode", "local")
        if not isinstance(raw_publish_mode, str):
            raise InvalidInputError("Auto Delivery publish_mode must be a string.")
        publish_mode = DeliveryPublishMode(raw_publish_mode)
        target_branch = validate_delivery_target_branch(auto_delivery.get("target_branch", ""))
    except (InvalidInputError, ValueError) as exc:
        raise PreflightError(f"Invalid Auto Delivery settings: {source}") from exc
    raw_auto_scan = payload.get("auto_scan", {})
    if not isinstance(raw_auto_scan, dict):
        raise PreflightError(f"Invalid Auto Scan settings: {source}")
    auto_scan = cast(dict[str, object], raw_auto_scan)
    auto_scan_enabled = auto_scan.get("enabled", False)
    create_jira_bugs = auto_scan.get("create_jira_bugs", False)
    jira_board_id = auto_scan.get("jira_board_id")
    lookback_days = auto_scan.get("lookback_days", 7)
    workflow_description = auto_scan.get("workflow_description", DEFAULT_AUTO_SCAN_DESCRIPTION)
    if not isinstance(auto_scan_enabled, bool):
        raise PreflightError(f"Invalid Auto Scan enabled value: {source}")
    if not isinstance(create_jira_bugs, bool):
        raise PreflightError(f"Invalid Auto Scan create_jira_bugs value: {source}")
    if jira_board_id is not None and (
        not isinstance(jira_board_id, int) or isinstance(jira_board_id, bool) or jira_board_id < 1
    ):
        raise PreflightError(f"Invalid Auto Scan Jira board ID: {source}")
    if (
        not isinstance(lookback_days, int)
        or isinstance(lookback_days, bool)
        or not 1 <= lookback_days <= 365
    ):
        raise PreflightError(f"Invalid Auto Scan lookback_days value: {source}")
    if not isinstance(workflow_description, str) or not workflow_description.strip():
        raise PreflightError(f"Invalid Auto Scan workflow_description value: {source}")
    if len(workflow_description.strip()) > 8_000:
        raise PreflightError(f"Auto Scan workflow_description is too long: {source}")
    try:
        scan_schedule = validate_schedule_expression(
            auto_scan.get("schedule_expression", DEFAULT_AUTO_SCAN_SCHEDULE),
            label="Auto Scan",
        )
    except InvalidInputError as exc:
        raise PreflightError(f"Invalid Auto Scan settings: {source}") from exc
    raw_flow_schedules = payload.get("flow_schedules", [])
    if not isinstance(raw_flow_schedules, list):
        raise PreflightError(f"Invalid Flow schedules: {source}")
    flow_schedules: list[FlowScheduleSettings] = []
    for raw_schedule in cast(list[object], raw_flow_schedules):
        if not isinstance(raw_schedule, dict):
            raise PreflightError(f"Invalid Flow schedule entry: {source}")
        schedule = cast(dict[str, object], raw_schedule)
        flow_id = schedule.get("flow_id")
        flow_enabled = schedule.get("enabled", False)
        expression = schedule.get("schedule_expression", DEFAULT_FLOW_SCHEDULE)
        skill_backed = schedule.get("skill_backed", False)
        if not isinstance(skill_backed, bool):
            raise PreflightError(f"Invalid Flow schedule source: {source}")
        if not isinstance(flow_id, str) or _FLOW_ID_PATTERN.fullmatch(flow_id) is None:
            raise PreflightError(f"Invalid Flow schedule ID: {source}")
        if not isinstance(flow_enabled, bool):
            raise PreflightError(f"Invalid Flow schedule enabled value: {source}")
        try:
            flow_schedules.append(
                FlowScheduleSettings(
                    flow_id=flow_id,
                    enabled=flow_enabled,
                    skill_backed=skill_backed,
                    schedule_expression=validate_schedule_expression(
                        expression,
                        label="Flow",
                    ),
                )
            )
        except InvalidInputError as exc:
            raise PreflightError(f"Invalid Flow schedule: {source}") from exc
    try:
        _validate_flow_schedules(tuple(flow_schedules))
    except InvalidInputError as exc:
        raise PreflightError(f"Invalid Flow schedules: {source}") from exc
    raw_auto_test = payload.get("auto_test", {})
    if isinstance(raw_auto_test, dict):
        # Accept retired fields only when loading an existing workspace profile.
        auto_test_fields = dict(cast(dict[str, object], raw_auto_test))
        for field in (
            "model",
            "use_capabilities",
            "allowed_mcp_servers",
            "qa_origins",
            "qa_environments",
            "backends",
        ):
            auto_test_fields.pop(field, None)
        raw_auto_test = auto_test_fields
    try:
        auto_test = AutoTestSettings.model_validate(raw_auto_test)
    except ValidationError as exc:
        raise PreflightError(f"Invalid Auto Test settings: {source}") from exc
    settings = WorkspaceSettings(
        workspace_id=workspace_id,
        feishu_webhook=FeishuWebhookSettings(enabled=enabled, url=url),
        auto_delivery=AutoDeliverySettings(
            enabled=auto_delivery_enabled,
            feishu_notifications=delivery_notifications,
            statuses=statuses,
            schedule_expression=schedule_expression,
            jira_site=jira_site,
            trigger_jql=trigger_jql,
            publish_mode=publish_mode,
            target_branch=target_branch,
        ),
        auto_scan=AutoScanSettings(
            enabled=auto_scan_enabled,
            lookback_days=lookback_days,
            create_jira_bugs=create_jira_bugs,
            jira_board_id=jira_board_id,
            schedule_expression=scan_schedule,
            workflow_description=workflow_description.strip(),
        ),
        flow_schedules=tuple(flow_schedules),
        auto_test=auto_test,
    )
    if "jira" in payload:
        raw_jira = payload["jira"]
        if not isinstance(raw_jira, dict):
            raise PreflightError(f"Invalid Jira settings: {source}")
        jira = cast(dict[str, object], raw_jira)
        try:
            settings = settings.with_jira(
                validate_jira_settings(jira.get("site"), jira.get("project"))
            )
        except InvalidInputError as exc:
            raise PreflightError(f"Invalid Jira settings: {source}") from exc
    settings = _migrate_scan_jira(settings, auto_scan)
    try:
        validate_auto_test_settings(settings.auto_test)
    except InvalidInputError as exc:
        raise PreflightError(f"Invalid Auto Test settings: {source}") from exc
    return settings


def _render(settings: WorkspaceSettings) -> str:
    lines = [
        f"schema_version = {SETTINGS_SCHEMA_VERSION}",
        f"workspace_id = {_toml_string(str(settings.workspace_id))}",
        "",
        "[feishu.webhook]",
        f"enabled = {'true' if settings.feishu_webhook.enabled else 'false'}",
    ]
    if settings.feishu_webhook.url:
        lines.append(f"url = {_toml_string(settings.feishu_webhook.url)}")
    lines.extend(
        [
            "",
            "[auto_delivery]",
            f"enabled = {'true' if settings.auto_delivery.enabled else 'false'}",
            f"feishu_notifications = {str(settings.auto_delivery.feishu_notifications).lower()}",
            f"schedule_expression = {_toml_string(settings.auto_delivery.schedule_expression)}",
            f"jira_site = {_toml_string(settings.auto_delivery.jira_site)}",
            f"trigger_jql = {_toml_string(settings.auto_delivery.trigger_jql)}",
            f"publish_mode = {_toml_string(settings.auto_delivery.publish_mode)}",
            f"target_branch = {_toml_string(settings.auto_delivery.target_branch)}",
        ]
    )
    if settings.auto_delivery.statuses:
        lines.extend(["", "[auto_delivery.statuses]"])
        lines.append(tomli_w.dumps(settings.auto_delivery.statuses.model_dump()).strip())
    lines.extend(
        [
            "",
            "[auto_scan]",
            f"enabled = {'true' if settings.auto_scan.enabled else 'false'}",
            f"lookback_days = {settings.auto_scan.lookback_days}",
            f"create_jira_bugs = {str(settings.auto_scan.create_jira_bugs).lower()}",
            f"schedule_expression = {_toml_string(settings.auto_scan.schedule_expression)}",
            f"workflow_description = {_toml_string(settings.auto_scan.workflow_description)}",
        ]
    )
    board_id = settings.auto_scan.jira_board_id
    if board_id is not None:
        lines.append(f"jira_board_id = {board_id}")
    if settings.jira is not None:
        lines.extend(
            [
                "",
                "[jira]",
                f"site = {_toml_string(settings.jira.site)}",
                f"project = {_toml_string(settings.jira.project)}",
            ]
        )
    for schedule in sorted(settings.flow_schedules, key=lambda item: item.flow_id):
        lines.extend(
            [
                "",
                "[[flow_schedules]]",
                f"flow_id = {_toml_string(schedule.flow_id)}",
                f"enabled = {'true' if schedule.enabled else 'false'}",
                f"schedule_expression = {_toml_string(schedule.schedule_expression)}",
            ]
        )
        if schedule.skill_backed:
            lines.append("skill_backed = true")
    return (
        "\n".join(lines)
        + "\n\n"
        + tomli_w.dumps(
            {"auto_test": settings.auto_test.model_dump(mode="json", exclude_none=True)}
        )
    )


def _toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _normalize_hook_instructions(values: object, *, label: str) -> tuple[str, ...]:
    """Accept bounded Agent instructions while retaining legacy hook IDs."""

    candidates: tuple[object, ...]
    if isinstance(values, str):
        candidates = (values,)
    elif isinstance(values, list):
        candidates = tuple(cast(list[object], values))
    elif isinstance(values, tuple):
        candidates = tuple(cast(tuple[object, ...], values))
    else:
        raise InvalidInputError(f"{label} must be text or a list of strings.")

    normalized: list[str] = []
    for candidate in candidates:
        if not isinstance(candidate, str):
            raise InvalidInputError(f"{label} must be strings.")
        if _UNSUPPORTED_PROMPT_CHARACTERS.search(candidate):
            raise InvalidInputError(f"{label} contain unsupported control characters.")
        instruction = candidate.replace("\r\n", "\n").replace("\r", "\n").strip()
        if instruction and instruction not in normalized:
            normalized.append(instruction)
    if len("\n".join(normalized)) > 8_000:
        raise InvalidInputError(f"{label} must not exceed 8000 characters.")
    return tuple(normalized)


def validate_schedule_expression(value: object, *, label: str = "Auto Delivery") -> str:
    """Validate the supported five-field numeric cron expression."""

    if not isinstance(value, str):
        raise InvalidInputError(f"{label} schedule_expression must be a string.")
    expression = value.strip()
    fields = expression.split()
    if len(fields) != 5 or any(not _CRON_FIELD_PATTERN.fullmatch(field) for field in fields):
        raise InvalidInputError(
            f"{label} schedule_expression must contain five numeric cron fields."
        )
    return expression


def _validate_auto_delivery(settings: AutoDeliverySettings) -> None:
    """Validate all values that control a scheduled Auto Delivery poll."""

    validate_schedule_expression(settings.schedule_expression)
    validate_delivery_jira_site(settings.jira_site)
    validate_delivery_jql(settings.trigger_jql)
    validate_delivery_target_branch(settings.target_branch)


def validate_auto_test_settings(settings: AutoTestSettings) -> None:
    validate_schedule_expression(settings.schedule_expression, label="Auto Test")
    if _UNSUPPORTED_PROMPT_CHARACTERS.search(settings.trigger_jql):
        raise InvalidInputError("Auto Test JQL contains unsupported control characters.")
    statuses = (settings.qa_status, settings.blocked_status, settings.done_status)
    for index, status in enumerate(statuses):
        for other in statuses[:index]:
            if jira_status_matches(status, other) or jira_status_matches(other, status):
                raise InvalidInputError("Use different Jira statuses for In QA, Blocked and Done.")
    if settings.enabled and (
        not settings.jira_site or not settings.jira_project or not settings.trigger_jql
    ):
        raise InvalidInputError("Configure the Jira site, project and query before scheduling.")


def validate_delivery_jira_site(value: object) -> str:
    """Accept an optional, credential-free Jira Cloud hostname."""

    if not isinstance(value, str):
        raise InvalidInputError("Auto Delivery Jira site must be a string.")
    site = value.strip().lower()
    if site and re.fullmatch(r"[a-z0-9][a-z0-9-]*\.atlassian\.net", site) is None:
        raise InvalidInputError(
            "Auto Delivery Jira site must be a host such as team.atlassian.net."
        )
    return site


def validate_jira_settings(site: object, project: object) -> JiraSettings:
    try:
        host = validate_delivery_jira_site(site)
    except InvalidInputError as exc:
        raise InvalidInputError("Enter a Jira Cloud site such as team.atlassian.net.") from exc
    if not host:
        raise InvalidInputError("Enter a Jira Cloud site such as team.atlassian.net.")
    if not isinstance(project, str) or not re.fullmatch(JIRA_PROJECT_KEY_PATTERN, project.strip()):
        raise InvalidInputError("Enter the exact Jira project key, such as TEAM.")
    return JiraSettings(host, project.strip())


def validate_delivery_jql(value: object) -> str:
    """Keep trigger queries bounded without interpreting JQL as code or a prompt."""

    if not isinstance(value, str) or len(value) > 8_000:
        raise InvalidInputError(
            "Auto Delivery trigger JQL must be text of at most 8000 characters."
        )
    if _UNSUPPORTED_PROMPT_CHARACTERS.search(value):
        raise InvalidInputError(
            "Auto Delivery trigger JQL contains unsupported control characters."
        )
    return value.strip()


def validate_delivery_target_branch(value: object) -> str:
    """Validate Git branch syntax without invoking Git during settings updates."""

    if not isinstance(value, str):
        raise InvalidInputError("Auto Delivery target branch must be a string.")
    branch = value.strip()
    if not branch:
        return branch
    invalid = (
        len(branch) > 256
        or branch == "@"
        or branch.startswith(("-", "/"))
        or branch.endswith(("/", "."))
        or re.search(r"[\x00-\x20\x7f~^:?*\[\\]", branch) is not None
        or any(part in branch for part in ("..", "@{", "//"))
        or any(part.startswith(".") or part.endswith(".lock") for part in branch.split("/"))
    )
    if invalid:
        raise InvalidInputError("Auto Delivery target branch must be a valid Git branch name.")
    return branch


def _validate_auto_scan(settings: AutoScanSettings) -> None:
    """Validate all values that control a scheduled Auto Scan poll."""

    if not 1 <= settings.lookback_days <= 365:
        raise InvalidInputError("Auto Scan lookback_days must be between 1 and 365.")
    if not settings.workflow_description.strip():
        raise InvalidInputError("Auto Scan workflow_description must not be empty.")
    if len(settings.workflow_description) > 8_000:
        raise InvalidInputError("Auto Scan workflow_description is too long.")
    if settings.jira_board_id is not None and (
        isinstance(settings.jira_board_id, bool) or settings.jira_board_id < 1
    ):
        raise InvalidInputError("Auto Scan Jira board ID must be a positive integer.")
    validate_schedule_expression(settings.schedule_expression, label="Auto Scan")


def _validate_flow_schedules(settings: tuple[FlowScheduleSettings, ...]) -> None:
    flow_ids: set[str] = set()
    for schedule in settings:
        if _FLOW_ID_PATTERN.fullmatch(schedule.flow_id) is None:
            raise InvalidInputError("Flow schedule ID is invalid.")
        if schedule.flow_id in flow_ids:
            raise InvalidInputError("Flow schedules must use unique Flow IDs.")
        flow_ids.add(schedule.flow_id)
        validate_schedule_expression(schedule.schedule_expression, label="Flow")


def _secure_directory(path: Path) -> None:
    try:
        path.chmod(0o700)
    except OSError as exc:
        raise PreflightError(f"Unable to secure Lumon user directory: {path}") from exc


def _secure_file(path: Path) -> None:
    try:
        path.chmod(0o600)
    except OSError as exc:
        raise PreflightError(f"Unable to secure Workspace settings: {path}") from exc
