"""Resolve Auto Test environments and login accounts for each platform."""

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
    WebTarget,
)
from lumon.auto_test.diagnostics import Redact, TestRedactor, redact_diagnostic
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


def ios_environment(target: IosTarget) -> TestEnvironment | None:
    """Resolve a known test variant from the configured iOS build or scheme."""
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


def platform_targets(
    settings: AutoTestSettings,
) -> dict[int, tuple[PlatformProfile, PlatformEnvironment]]:
    """Match each environment to its private run-scoped credentials."""
    pairs = (
        (profile, env) for profile in platform_profiles(settings) for env in profile.environments
    )
    return dict(enumerate(pairs, start=1))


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
                        "has_custom_build": bool(env.build_command)
                        and profile.platform != "web"
                        and not env.fetch_url,
                        **({"prebuilt": True} if env.fetch_url else {}),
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


_BUILD_SCRIPT = re.compile(r"build(?:[:.-][A-Za-z0-9_-]+)*")
_TEST_VARIANTS: dict[str, TestEnvironment] = {
    "test": "test",
    "qa": "test",
    "staging": "staging",
    "dev": "development",
    "development": "development",
    "uat": "uat",
}


def web_environment(target: WebTarget) -> TestEnvironment:
    """Confirm the environment of a local Web build."""

    detected = _build_environment(
        tuple(
            argument
            for step in target.build
            for argument in step
            if _BUILD_SCRIPT.fullmatch(argument)
        )
    )
    if detected is not None and target.environment not in {None, detected}:
        raise PreflightError("The Web build conflicts with its configured test environment.")
    environment = target.environment or detected
    if environment is None:
        if not target.build:
            return "development"
        raise PreflightError("Could not confirm a test environment for the Web build.")
    return environment


def _build_environment(scripts: tuple[str, ...]) -> TestEnvironment | None:
    variants: set[TestEnvironment] = {
        _TEST_VARIANTS[token]
        for script in scripts
        for token in re.split(r"[:._-]", script.lower())
        if token in _TEST_VARIANTS
    }
    if len(variants) > 1:
        raise PreflightError("The Web build specifies more than one test environment.")
    return next(iter(variants), None)
