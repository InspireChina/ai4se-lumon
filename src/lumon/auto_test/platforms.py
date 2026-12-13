"""Resolve Auto Test environments and login accounts for each platform."""

import re
from dataclasses import dataclass, field
from pathlib import PurePath

from lumon.auto_test.config import (
    QA_PASSWORD_VARIABLE,
    QA_USERNAME_VARIABLE,
    AutoTestSettings,
    IosTarget,
    LoginProfile,
    Platform,
    PlatformEnvironment,
    PlatformProfile,
    SavedLoginProfile,
    TargetSetup,
    TestEnvironment,
    WebTarget,
)
from lumon.auto_test.diagnostics import Redact, TestRedactor, redact_diagnostic
from lumon.auto_test.targets import (
    IosChoice,
    IosEnvironmentChoice,
    MobileEnvironmentChoice,
    WebChoice,
    web_environment,
)
from lumon.errors import PreflightError

_IOS_CONFIG = re.compile(r".+\.(dev|development|test|qa|local|uat|staging)\.[^.]+", re.IGNORECASE)
_KINDS: dict[str, TestEnvironment] = {
    "dev": "development",
    "development": "development",
    "test": "test",
    "qa": "test",
    "local": "development",
    "uat": "uat",
    "staging": "staging",
}


def ios_environment(target: IosTarget | IosChoice) -> TestEnvironment | None:
    """Resolve a known test variant from the configured iOS build or scheme."""
    if isinstance(target, IosChoice):
        steps = ((target.qa_config_file,),) if target.qa_config_file else ()
    else:
        steps = target.build
    variants: set[TestEnvironment] = {
        _KINDS[match[1].lower()]
        for step in steps
        for argument in step
        if (match := _IOS_CONFIG.fullmatch(PurePath(argument).name))
    }
    if variants:
        return variants.pop() if len(variants) == 1 else None
    scheme = target.scheme.lower()
    return next((kind for suffix, kind in _KINDS.items() if scheme.endswith(suffix)), None)


def _profile(platform: Platform, repository: str, kind: TestEnvironment) -> PlatformProfile:
    return PlatformProfile(
        name=f"{repository[:74]} ({'Web' if platform == 'web' else 'iOS'})",
        platform=platform,
        repository=repository,
        environments=(
            PlatformEnvironment(name="DEV" if kind == "development" else kind.upper(), kind=kind),
        ),
    )


def platform_profiles(settings: AutoTestSettings) -> tuple[PlatformProfile, ...]:
    if settings.platforms is not None:
        return settings.platforms
    profiles: list[PlatformProfile] = []
    if settings.web is not None:
        try:
            kind = web_environment(settings.web)
        except PreflightError:
            # Keep the legacy target intact when its environment is ambiguous.
            pass
        else:
            profiles.append(_profile("web", settings.web.repository, kind))
    if settings.ios is not None and (ios_kind := ios_environment(settings.ios)):
        profiles.append(_profile("ios", settings.ios.repository, ios_kind))
    return tuple(profiles)


def planner_platform_context(
    settings: AutoTestSettings,
    *,
    redact: Redact | None = None,
    redact_username: Redact | None = None,
    include_usernames: bool = True,
) -> list[dict[str, object]]:
    """Give the planner target details and account summaries."""
    clean = redact or TestRedactor.from_settings(settings, {})
    clean_username = redact_username or TestRedactor.from_settings(
        settings, {}, include_usernames=False
    )
    contexts: list[dict[str, object]] = []
    for profile_number, profile in enumerate(platform_profiles(settings), 1):
        default = profile.environments[0]
        contexts.append(
            {
                "name": clean(profile.name),
                "platform": profile.platform,
                "repository": clean(profile.repository),
                "default_environment": {
                    "name": clean(default.name),
                    "kind": default.kind,
                    "description": clean(default.description),
                },
                "environments": [
                    {
                        "name": clean(env.name),
                        "kind": env.kind,
                        "description": clean(env.description),
                        "deployed": bool(env.app_url)
                        and not env.startup_command
                        and profile.platform == "web",
                        "app_url": redact_diagnostic(env.app_url, clean),
                        "has_startup_command": bool(env.startup_command)
                        and profile.platform == "web",
                        "has_custom_build": bool(env.build_command) and profile.platform != "web",
                        "login_accounts": [
                            {
                                "id": reference,
                                "note": clean(account.note),
                                **(
                                    {"username": clean_username(account.username)}
                                    if include_usernames and isinstance(account, SavedLoginProfile)
                                    else {}
                                ),
                            }
                            for reference, account in platform_account_pool(
                                profile_number, environment_number, env
                            ).items()
                        ],
                    }
                    for environment_number, env in enumerate(profile.environments, 1)
                ],
            }
        )
    return contexts


def platform_account_pool(
    profile_number: int, environment_number: int, environment: PlatformEnvironment
) -> dict[str, LoginProfile]:
    # Planning and execution use the same immutable settings for the run.
    return {
        f"QA-{profile_number}-{environment_number}-{number}": account
        for number, account in enumerate(environment.accounts, 1)
    }


def portal_creators(
    settings: AutoTestSettings, kind: TestEnvironment
) -> tuple[tuple[str, str], ...]:
    """Only expose role IDs for unambiguous, authorized QA portals."""
    creators: list[tuple[str, str]] = []
    for number, profile in enumerate(settings.platforms or (), 1):
        if profile.platform != "web":
            continue
        candidates = [
            (index, env)
            for index, env in enumerate(profile.environments, 1)
            if env.kind == kind and (env.app_url or env.startup_command)
        ]
        if len(candidates) != 1:
            continue
        index, env = candidates[0]
        for key, account in platform_account_pool(number, index, env).items():
            if isinstance(account, SavedLoginProfile) and "[auto-test:create]" in account.note:
                creators.append((profile.name, key))
    return tuple(creators)


def _platform_accounts(
    settings: AutoTestSettings,
    platform: Platform,
    repository: str,
    environment: TestEnvironment | None,
) -> dict[str, LoginProfile]:
    pool: dict[str, LoginProfile] = {}
    for profile_number, profile in enumerate(platform_profiles(settings), 1):
        if profile.platform != platform or profile.repository != repository:
            continue
        for environment_number, item in enumerate(profile.environments, 1):
            if environment is None or item.kind == environment:
                pool.update(platform_account_pool(profile_number, environment_number, item))
    return pool


def web_login_setup(
    settings: AutoTestSettings, target: WebTarget, reference: str | None
) -> tuple[tuple[TargetSetup, ...], dict[str, str]]:
    """Resolve the case's account before the browser starts recording."""
    pool = _platform_accounts(settings, "web", target.repository, web_environment(target))
    return _login_setup(target.setup, pool, reference, "Web")


def ios_login_setup(
    settings: AutoTestSettings, target: IosTarget, reference: str | None
) -> tuple[tuple[TargetSetup, ...], dict[str, str]]:
    """Resolve the case's account before the iOS simulator starts recording."""
    environment = ios_environment(target)
    if environment is None and reference is not None:
        raise PreflightError(
            "Could not confirm the iOS environment for the selected login account."
        )
    pool = _platform_accounts(settings, "ios", target.repository, environment)
    return _login_setup(target.setup, pool, reference, "iOS")


def _login_setup(
    setup: tuple[TargetSetup, ...],
    pool: dict[str, LoginProfile],
    reference: str | None,
    platform: str,
) -> tuple[tuple[TargetSetup, ...], dict[str, str]]:
    has_login_steps = any(step.action == "fill" for step in setup)
    if reference is None:
        # A guest case must skip login. Legacy targets without a pool keep their setup.
        return ((), {}) if pool and has_login_steps else (setup, {})

    account = pool.get(reference)
    if account is None:
        raise PreflightError(
            f"The case's login account is unavailable for this {platform} environment."
        )
    if not has_login_steps:
        if isinstance(account, SavedLoginProfile):
            return setup, {}
        raise PreflightError(
            f"The {platform} test target needs login steps to use a saved account."
        )
    steps = _bind_login_steps(setup, account, tuple(pool.values()), platform)
    if not isinstance(account, SavedLoginProfile):
        return steps, {}
    # An empty value prevents falling back to an environment password for this account.
    password = account.password.get_secret_value() if account.password is not None else ""
    return steps, {
        account.username_variable: account.username,
        account.password_variable: password,
    }


@dataclass(frozen=True, slots=True)
class PlatformLogin:
    setup: tuple[TargetSetup, ...]
    credentials: dict[str, str] = field(repr=False)
    accounts: tuple[tuple[str, SavedLoginProfile], ...] = field(repr=False)
    reference: str | None

    def placeholders(self) -> dict[str, str]:
        fields: dict[str, str] = {}
        for reference, account in self.accounts:
            fields["{{" + reference + ".username}}"] = account.username
            if account.password:
                fields["{{" + reference + ".password}}"] = account.password.get_secret_value()
        return fields

    @property
    def has_password(self) -> bool:
        return any(account.password is not None for _, account in self.accounts)


def platform_login(
    settings: AutoTestSettings,
    platform: Platform,
    selection: tuple[str, PlatformEnvironment] | None,
    setup: tuple[TargetSetup, ...],
    reference: str | None,
) -> PlatformLogin:
    pool: dict[str, LoginProfile] = {}
    for profile_number, profile in enumerate(platform_profiles(settings), 1):
        if profile.platform != platform:
            continue
        for environment_number, environment in enumerate(profile.environments, 1):
            if selection == (profile.name, environment):
                pool = platform_account_pool(profile_number, environment_number, environment)
    label = {"web": "Web", "ios": "iOS", "android": "Android"}[platform]
    steps, credentials = _login_setup(setup, pool, reference, label)
    if reference is None:
        return PlatformLogin(steps, credentials, (), None)
    accounts = tuple(
        (key, account) for key, account in pool.items() if isinstance(account, SavedLoginProfile)
    )
    return PlatformLogin(steps, credentials, accounts, reference)


def _bind_login_steps(
    steps: tuple[TargetSetup, ...],
    account: LoginProfile,
    pool: tuple[LoginProfile, ...],
    platform: str,
) -> tuple[TargetSetup, ...]:
    usernames = {QA_USERNAME_VARIABLE, *(item.username_variable for item in pool)}
    passwords = {QA_PASSWORD_VARIABLE, *(item.password_variable for item in pool)}
    bound: list[TargetSetup] = []
    for step in steps:
        if step.action != "fill":
            bound.append(step)
            continue
        username = step.environment_variable in usernames
        password = step.environment_variable in passwords
        if username == password:
            raise PreflightError(
                f"Use an unambiguous username or password variable in {platform} login."
            )
        variable = account.username_variable if username else account.password_variable
        bound.append(step.model_copy(update={"environment_variable": variable}))
    return tuple(bound)


def select_web_environment(
    settings: AutoTestSettings, choice: WebChoice | None, *, target_name: str | None = None
) -> tuple[PlatformProfile, PlatformEnvironment] | None:
    profiles = [profile for profile in platform_profiles(settings) if profile.platform == "web"]
    if choice is not None and choice.target is not None:
        if target_name is not None and target_name != choice.target:
            raise PreflightError("The selected Web build does not match the named platform.")
        target_name = choice.target
    if target_name is not None:
        profiles = [profile for profile in profiles if profile.name == target_name]
        if not profiles:
            raise PreflightError(f"No configured Web platform is named {target_name!r}.")
    if not profiles:
        return None
    if choice is None:
        return profiles[0], profiles[0].environments[0]
    profiles = [profile for profile in profiles if profile.repository == choice.repository]
    if not profiles:
        raise PreflightError("The selected web repository is not configured for this platform.")
    candidates = (
        (profile, env)
        for profile in profiles
        for env in profile.environments
        if env.kind == choice.environment
        and (choice.environment_name is None or env.name == choice.environment_name)
    )
    selected = next(candidates, None)
    if selected is None:
        raise PreflightError("The selected Web environment is not configured for this repository.")
    return selected


def select_ios_environment(
    settings: AutoTestSettings,
    choice: IosEnvironmentChoice | None,
    *,
    target_name: str | None = None,
) -> tuple[PlatformProfile, PlatformEnvironment] | None:
    return _select_mobile_environment(settings, choice, "ios", target_name)


def select_android_environment(
    settings: AutoTestSettings,
    choice: MobileEnvironmentChoice | None,
    *,
    target_name: str | None = None,
) -> tuple[PlatformProfile, PlatformEnvironment] | None:
    return _select_mobile_environment(settings, choice, "android", target_name)


def _select_mobile_environment(
    settings: AutoTestSettings,
    choice: MobileEnvironmentChoice | None,
    platform: Platform,
    target_name: str | None,
) -> tuple[PlatformProfile, PlatformEnvironment] | None:
    label = "Android" if platform == "android" else "iOS"
    profiles = [profile for profile in platform_profiles(settings) if profile.platform == platform]
    if choice is not None and choice.target is not None:
        if target_name is not None and target_name != choice.target:
            raise PreflightError(f"The selected {label} build does not match the named platform.")
        target_name = choice.target
    if target_name is not None:
        profiles = [profile for profile in profiles if profile.name == target_name]
        if not profiles:
            raise PreflightError(f"No configured {label} platform is named {target_name!r}.")
    if not profiles:
        if choice is not None and choice.environment_name is not None:
            raise PreflightError(f"Select a configured {label} environment.")
        return None
    if choice is None:
        return profiles[0], profiles[0].environments[0]
    for profile in profiles:
        if profile.repository != choice.repository:
            continue
        if choice.environment_name is None:
            return profile, profile.environments[0]
        for env in profile.environments:
            if env.name == choice.environment_name:
                return profile, env
    raise PreflightError(f"The selected {label} repository or environment is not configured.")
