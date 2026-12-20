"""Machine-local Auto Test settings and approved QA targets."""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import PurePosixPath
from typing import Annotated, Literal, Self, cast
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    FieldSerializationInfo,
    SecretStr,
    StrictBool,
    field_serializer,
    field_validator,
    model_validator,
)

Platform = Literal["web", "ios", "android"]
TestEnvironment = Literal["test", "staging", "development", "uat"]
IDENTIFIER_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$"
Identifier = Annotated[str, Field(pattern=IDENTIFIER_PATTERN)]
Command = Annotated[tuple[str, ...], Field(min_length=1, max_length=64)]
ApprovedOrigins = Annotated[tuple[str, ...], Field(max_length=32)]
JiraStatusName = Annotated[
    str, Field(min_length=1, max_length=100, pattern=r"^[^\x00-\x1f\x7f-\x9f]+$")
]
DEFAULT_QA_STATUS = "IN QA"
DEFAULT_BLOCKED_STATUS = "Block"
DEFAULT_DONE_STATUS = "Done"
AUTO_TEST_TIMEOUT_SECONDS = 12 * 60 * 60
BUILD_TIMEOUT_SECONDS = 2 * 60 * 60
PLATFORM_CREDENTIALS_STORAGE = object()


class SettingsModel(BaseModel):
    model_config = ConfigDict(
        frozen=True, extra="forbid", str_strip_whitespace=True, hide_input_in_errors=True
    )


class TargetSetup(SettingsModel):
    """A configured setup instruction. Login values stay on the worker."""

    action: Literal["click", "fill", "wait"]
    selector: str = Field(min_length=1, max_length=500)
    environment_variable: str = Field(default="", pattern=r"^([A-Z][A-Z0-9_]{0,79})?$")

    @field_validator("environment_variable")
    @classmethod
    def validate_account_variable(cls, value: str) -> str:
        if value and not value.startswith("LUMON_QA_"):
            raise ValueError("QA account variables must start with LUMON_QA_.")
        return value


class BuildTarget(SettingsModel):
    repository: Identifier
    build: tuple[Command, ...] = Field(default=(), max_length=12)
    setup: tuple[TargetSetup, ...] = Field(default=(), max_length=16)

    @field_validator("build")
    @classmethod
    def validate_build(cls, commands: tuple[Command, ...]) -> tuple[Command, ...]:
        for command in commands:
            if not command[0] or any("\0" in arg or len(arg) > 2000 for arg in command):
                raise ValueError("Build commands must be nonempty argument arrays.")
        return commands


class WebTarget(BuildTarget):
    environment: TestEnvironment | None = None
    directory: str = "."
    output: str
    base_path: str = "/"
    start_path: str = "/"

    @field_validator("directory", "output")
    @classmethod
    def validate_output(cls, value: str) -> str:
        return value if value == "." else relative_path(value)

    @field_validator("base_path", "start_path")
    @classmethod
    def validate_start_path(cls, value: str) -> str:
        if (
            not value.startswith("/")
            or value.startswith("//")
            or "\\" in value
            or any(part == ".." for part in value.split("/"))
        ):
            raise ValueError("The Web start path must be on the local test server.")
        return value


class IosTarget(BuildTarget):
    project: str
    scheme: str = Field(min_length=1, max_length=120)
    configuration: str = Field(default="Debug", min_length=1, max_length=120)
    app: str = Field(max_length=160)
    bundle_id: Identifier
    device_type: Identifier
    runtime: Identifier

    @field_validator("project")
    @classmethod
    def validate_project(cls, value: str) -> str:
        if not value.endswith((".xcworkspace", ".xcodeproj")):
            raise ValueError("Specify an Xcode project or workspace.")
        return relative_path(value)

    @field_validator("app")
    @classmethod
    def validate_app(cls, value: str) -> str:
        if not value.endswith(".app") or "/" in value or "\\" in value:
            raise ValueError("Specify the simulator .app product name.")
        return value


class QABackend(SettingsModel):
    """Legacy profile data retained for round trips. Auto Test never requests these URLs."""

    repository: Identifier
    version_url: str
    environment: TestEnvironment | None = None

    @field_validator("version_url")
    @classmethod
    def validate_version_url(cls, value: str) -> str:
        https_origin(value)
        if urlsplit(value).query:
            raise ValueError("QA version URLs must not contain query parameters.")
        return value


JIRA_PROJECT_KEY_PATTERN = r"[A-Z][A-Z0-9_]{1,63}"


ProfileName = Annotated[str, Field(min_length=1, max_length=80)]
CredentialReference = Annotated[str, Field(pattern=r"^LUMON_QA_[A-Z0-9_]{1,70}$")]
QA_USERNAME_VARIABLE = "LUMON_QA_USERNAME"
QA_PASSWORD_VARIABLE = "LUMON_QA_PASSWORD"


def _unique_names(names: Iterable[str]) -> None:
    seen: set[str] = set()
    for name in names:
        if name.casefold() in seen:
            raise ValueError("Names must be unique within their group.")
        seen.add(name.casefold())


class LoginProfile(SettingsModel):
    note: str = Field(default="", max_length=240, validation_alias=AliasChoices("note", "name"))
    username_variable: CredentialReference
    password_variable: CredentialReference

    @model_validator(mode="after")
    def distinct_variables(self) -> Self:
        if self.username_variable == self.password_variable:
            raise ValueError("Use different variables for the username and password.")
        return self


class SavedLoginProfile(LoginProfile):
    model_config = ConfigDict(str_strip_whitespace=False)

    username: str = Field(min_length=1, max_length=512)
    username_variable: CredentialReference = QA_USERNAME_VARIABLE
    password_variable: CredentialReference = QA_PASSWORD_VARIABLE
    credential_id: UUID | None = None
    password: SecretStr | None = Field(default=None, repr=False, min_length=1, max_length=4096)

    @field_validator("username")
    @classmethod
    def require_username(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Enter a username.")
        return value

    @field_validator("note", "username_variable", "password_variable", mode="before")
    @classmethod
    def strip_profile_metadata(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value

    @field_serializer("password")
    def serialize_password(
        self, value: SecretStr | None, info: FieldSerializationInfo
    ) -> str | None:
        if value is not None and info.context is PLATFORM_CREDENTIALS_STORAGE:
            return value.get_secret_value()
        return None


class PlatformEnvironment(SettingsModel):
    name: ProfileName
    kind: TestEnvironment
    description: str = Field(default="", max_length=240)
    startup_command: str = Field(default="", max_length=1024, repr=False)
    app_url: str = Field(default="", max_length=2048)
    fetch_url: SecretStr | None = Field(default=None, max_length=4096, repr=False)
    build_command: str = Field(default="", max_length=2048, repr=False)
    app_path: str = Field(default="", max_length=500)
    bundle_id: str = Field(default="", max_length=128)
    setup: tuple[TargetSetup, ...] = Field(default=(), max_length=16)
    accounts: tuple[SavedLoginProfile | LoginProfile, ...] = Field(default=(), max_length=32)

    @field_validator("startup_command")
    @classmethod
    def validate_startup_command(cls, value: str) -> str:
        if "\0" in value:
            raise ValueError("The Web startup command contains an invalid character.")
        return value

    @field_validator("app_url")
    @classmethod
    def validate_app_url(cls, value: str) -> str:
        if value:
            http_origin(value)
        return value

    @field_validator("fetch_url")
    @classmethod
    def validate_fetch(cls, secret: SecretStr | None) -> SecretStr | None:
        if not secret:
            return None
        url = secret.get_secret_value()
        if url == "**********":
            return secret
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.fragment
            or parsed.port == 0
            or re.search(r'[\s\x00-\x1f\x7f"\\]', url)
        ):
            raise ValueError("Use an HTTPS artifact or workflow URL.")
        return secret

    @field_serializer("fetch_url")
    def serialize_fetch(self, secret: SecretStr | None, info: FieldSerializationInfo) -> str | None:
        if secret and info.context is PLATFORM_CREDENTIALS_STORAGE:
            return secret.get_secret_value()
        return str(secret) if secret else None

    @field_validator("build_command")
    @classmethod
    def validate_build_command(cls, value: str) -> str:
        if "\0" in value:
            raise ValueError("The build command contains an invalid character.")
        return value

    @field_validator("app_path")
    @classmethod
    def validate_app_path(cls, value: str) -> str:
        if value and not relative_path(value).endswith(".app"):
            raise ValueError("Specify a relative path to a simulator .app.")
        return value

    @field_validator("bundle_id")
    @classmethod
    def validate_bundle_id(cls, value: str) -> str:
        if value and not re.fullmatch(IDENTIFIER_PATTERN, value):
            raise ValueError("Specify a valid iOS bundle identifier.")
        return value

    @model_validator(mode="before")
    @classmethod
    def read_legacy_accounts(cls, fields: object) -> object:
        if isinstance(fields, dict):
            environment = cast(dict[str, object], fields)
            return {key: value for key, value in environment.items() if key != "selected_account"}
        return fields


class PlatformProfile(SettingsModel):
    name: ProfileName
    platform: Platform
    repository: Identifier
    # The first environment is the platform default.
    environments: tuple[PlatformEnvironment, ...] = Field(min_length=1, max_length=32)

    @model_validator(mode="after")
    def validate_android_build(self) -> Self:
        if self.platform == "web" and any(env.fetch_url for env in self.environments):
            raise ValueError("Use App URL for Web.")
        if self.platform == "android":
            for environment in self.environments:
                if not environment.build_command and not environment.fetch_url:
                    raise ValueError(
                        "Set a Fetch URL or Android build command that produces one APK."
                    )
                if environment.app_path or environment.bundle_id or environment.setup:
                    raise ValueError("Android uses APK metadata and test accounts for setup.")
        return self

    @property
    def needs_startup_url(self) -> bool:
        return self.platform == "web" and any(
            env.startup_command and not env.app_url for env in self.environments
        )

    @field_validator("environments")
    @classmethod
    def distinct_environments(
        cls, environments: tuple[PlatformEnvironment, ...]
    ) -> tuple[PlatformEnvironment, ...]:
        _unique_names(env.name for env in environments)
        return environments


class AutoTestPlatformSettings(SettingsModel):
    platforms: tuple[PlatformProfile, ...] | None = Field(default=None, max_length=64)

    @field_validator("platforms")
    @classmethod
    def distinct_platforms(
        cls, platforms: tuple[PlatformProfile, ...] | None
    ) -> tuple[PlatformProfile, ...] | None:
        if platforms is not None:
            _unique_names(profile.name for profile in platforms)
        return platforms


class AutoTestControls(AutoTestPlatformSettings):
    enabled: StrictBool = False
    schedule_expression: str = "*/5 * * * *"
    jira_site: str = Field(default="", pattern=r"^([a-z0-9][a-z0-9-]*\.atlassian\.net)?$")
    jira_project: str = Field(default="", pattern=rf"^({JIRA_PROJECT_KEY_PATTERN})?$")
    trigger_jql: str = Field(default="", max_length=8000)
    qa_status: JiraStatusName = DEFAULT_QA_STATUS
    blocked_status: JiraStatusName = DEFAULT_BLOCKED_STATUS
    done_status: JiraStatusName = DEFAULT_DONE_STATUS


class AutoTestSettings(AutoTestControls):
    """Keep operator-approved targets and services in the local Workspace profile."""

    qa_origins: ApprovedOrigins = ()  # Read legacy profiles without granting network access.
    qa_environments: dict[TestEnvironment, ApprovedOrigins] = Field(
        default_factory=dict[TestEnvironment, ApprovedOrigins]
    )
    web: WebTarget | None = None
    ios: IosTarget | None = None
    backends: tuple[QABackend, ...] = Field(default=(), max_length=16)

    @field_validator("qa_origins")
    @classmethod
    def validate_origins(cls, values: ApprovedOrigins) -> ApprovedOrigins:
        _validate_origins(values)
        return values

    @field_validator("qa_environments")
    @classmethod
    def validate_environments(
        cls, environments: dict[TestEnvironment, ApprovedOrigins]
    ) -> dict[TestEnvironment, ApprovedOrigins]:
        registered: set[tuple[str, int]] = set()
        for origins in environments.values():
            _validate_origins(origins)
            for origin in origins:
                parsed = urlsplit(origin)
                hostname = parsed.hostname or ""
                endpoint = (hostname.rstrip("."), parsed.port if parsed.port is not None else 443)
                if endpoint in registered:
                    raise ValueError("Register each HTTPS origin in one test environment only.")
                registered.add(endpoint)
        return environments


def jira_status_matches(value: object, target: str) -> bool:
    if not isinstance(value, str):
        return False
    name = " ".join(value.split()).casefold()
    expected = " ".join(target.split()).casefold()
    if expected in {
        DEFAULT_QA_STATUS.casefold(),
        DEFAULT_BLOCKED_STATUS.casefold(),
        DEFAULT_DONE_STATUS.casefold(),
    }:
        name = name.removesuffix(" (migrated)")
    return name == expected


def _validate_origins(origins: ApprovedOrigins) -> None:
    for origin in origins:
        if https_origin(origin) != origin:
            raise ValueError("List HTTPS QA origins without paths or query parameters.")


def relative_path(value: str) -> str:
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or not path.parts or "\\" in value or "\0" in value:
        raise ValueError("Specify a relative path inside the source snapshot.")
    return value


def http_origin(value: str) -> str:
    message = "Specify a credential-free HTTP or HTTPS URL."
    if re.search(r"[\s\x00-\x1f\x7f\\]", value):
        raise ValueError(message)
    parsed = urlsplit(value)
    hostname = parsed.hostname
    if (
        parsed.scheme not in {"http", "https"}
        or not hostname
        or "%" in hostname
        or re.search(r'[<>"^`{|}]', hostname)
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ValueError(message)
    port = f":{parsed.port}" if parsed.port is not None else ""
    host = f"[{hostname}]" if ":" in hostname else hostname
    if not re.fullmatch(re.escape(host) + r"(?::[0-9]+)?", parsed.netloc, re.IGNORECASE):
        raise ValueError(message)
    return f"{parsed.scheme}://{host}{port}"


def https_origin(value: str) -> str:
    endpoint = http_origin(value)
    if not endpoint.startswith("https://"):
        raise ValueError("Specify a credential-free HTTPS URL.")
    return endpoint
