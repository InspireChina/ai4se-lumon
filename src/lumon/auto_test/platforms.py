"""Project named, non-production environments from legacy local build settings."""

import re
from pathlib import PurePath

from lumon.auto_test.config import (
    AutoTestSettings,
    IosTarget,
    LoginProfile,
    Platform,
    PlatformEnvironment,
    PlatformProfile,
    SavedLoginProfile,
    TestEnvironment,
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
    """Expose only non-secret profile metadata to the planner."""
    contexts: list[dict[str, object]] = []
    for profile in platform_profiles(settings):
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
                    {"name": env.name, "kind": env.kind} for env in profile.environments
                ],
                "default_login_profile": default.selected_account or "guest",
                "login_profiles": [account.name for account in default.accounts],
            }
        )
    return contexts


def saved_web_login_values(
    settings: AutoTestSettings, repository: str, environment: TestEnvironment
) -> dict[str, str]:
    selected: list[LoginProfile] = []
    for profile in platform_profiles(settings):
        if profile.platform != "web" or profile.repository != repository:
            continue
        default = profile.environments[0]
        matching = (
            (default,)
            if default.kind == environment
            else tuple(item for item in profile.environments if item.kind == environment)
        )
        selected.extend(
            account
            for item in matching
            for account in item.accounts
            if account.name == item.selected_account
        )
    saved = next((account for account in selected if isinstance(account, SavedLoginProfile)), None)
    if saved is None:
        return {}
    if len(selected) > 1:
        raise PreflightError("More than one login profile is selected for this Web environment.")
    # An empty value prevents falling back to an environment password for this profile.
    password = saved.password.get_secret_value() if saved.password is not None else ""
    return {
        saved.username_variable: saved.username,
        saved.password_variable: password,
    }
