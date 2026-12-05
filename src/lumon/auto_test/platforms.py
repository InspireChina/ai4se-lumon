"""Project named, non-production environments from legacy local build settings."""

import re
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
from lumon.auto_test.targets import web_environment
from lumon.errors import PreflightError

_IOS_CONFIG = re.compile(r"(?:index|config)\.(dev|development|test|uat|staging)\.js")
_KINDS: dict[str, TestEnvironment] = {
    "dev": "development",
    "development": "development",
    "test": "test",
    "uat": "uat",
    "staging": "staging",
}


def _ios_environment(target: IosTarget) -> TestEnvironment | None:
    variants: set[TestEnvironment] = {
        _KINDS[match[1]]
        for step in target.build
        for argument in step
        if (match := _IOS_CONFIG.fullmatch(PurePath(argument).name))
    }
    return variants.pop() if len(variants) == 1 else None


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
    if settings.ios is not None and (ios_kind := _ios_environment(settings.ios)):
        profiles.append(_profile("ios", settings.ios.repository, ios_kind))
    return tuple(profiles)


def planner_platform_context(settings: AutoTestSettings) -> list[dict[str, object]]:
    """Give the planner account references and notes without credential values."""
    contexts: list[dict[str, object]] = []
    for profile_number, profile in enumerate(platform_profiles(settings), 1):
        default = profile.environments[0]
        contexts.append(
            {
                "name": profile.name,
                "platform": profile.platform,
                "repository": profile.repository,
                "default_environment": {
                    "name": default.name,
                    "kind": default.kind,
                    "description": default.description,
                },
                "environments": [
                    {
                        "name": env.name,
                        "kind": env.kind,
                        "login_accounts": [
                            {"id": reference, "note": account.note}
                            for reference, account in _account_pool(
                                profile_number, environment_number, env
                            ).items()
                        ],
                    }
                    for environment_number, env in enumerate(profile.environments, 1)
                ],
            }
        )
    return contexts


def _account_pool(
    profile_number: int, environment_number: int, environment: PlatformEnvironment
) -> dict[str, LoginProfile]:
    # Planning and execution use the same immutable settings for the run.
    return {
        f"QA-{profile_number}-{environment_number}-{number}": account
        for number, account in enumerate(environment.accounts, 1)
    }


def _web_accounts(
    settings: AutoTestSettings, repository: str, environment: TestEnvironment
) -> dict[str, LoginProfile]:
    pool: dict[str, LoginProfile] = {}
    for profile_number, profile in enumerate(platform_profiles(settings), 1):
        if profile.platform != "web" or profile.repository != repository:
            continue
        for environment_number, item in enumerate(profile.environments, 1):
            if item.kind == environment:
                pool.update(_account_pool(profile_number, environment_number, item))
    return pool


def web_login_setup(
    settings: AutoTestSettings, target: WebTarget, reference: str | None
) -> tuple[tuple[TargetSetup, ...], dict[str, str]]:
    """Resolve the case's account before the browser starts recording."""
    pool = _web_accounts(settings, target.repository, web_environment(target))
    has_login_steps = any(step.action == "fill" for step in target.setup)
    if reference is None:
        # A guest case must skip login. Legacy targets without a pool keep their setup.
        return ((), {}) if pool and has_login_steps else (target.setup, {})

    account = pool.get(reference)
    if account is None:
        raise PreflightError("The case's login account is unavailable for this Web environment.")
    if not has_login_steps:
        raise PreflightError("The Web test target needs login steps to use a saved account.")
    steps = _bind_login_steps(target.setup, account, tuple(pool.values()))
    if not isinstance(account, SavedLoginProfile):
        return steps, {}
    # An empty value prevents falling back to an environment password for this account.
    password = account.password.get_secret_value() if account.password is not None else ""
    return steps, {
        account.username_variable: account.username,
        account.password_variable: password,
    }


def _bind_login_steps(
    steps: tuple[TargetSetup, ...], account: LoginProfile, pool: tuple[LoginProfile, ...]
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
            raise PreflightError("Use an unambiguous username or password variable in Web login.")
        variable = account.username_variable if username else account.password_variable
        bound.append(step.model_copy(update={"environment_variable": variable}))
    return tuple(bound)
