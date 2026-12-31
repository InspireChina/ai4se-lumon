"""Distribution policy for local Workspace files. Never report matched content."""

from __future__ import annotations

import re
from pathlib import PurePosixPath
from urllib.parse import unquote

from lumon.errors import PreflightError

_SKIP_NAMES = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".ds_store",
        "__pycache__",
        ".venv",
        "venv",
        "node_modules",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        ".nox",
        ".coverage",
        ".hypothesis",
        "__snapshots__",
        ".test_cache",
        "test-output",
        ".nyc_output",
        "coverage",
        "htmlcov",
        ".cache",
        "test-results",
        "playwright-report",
        "tests",
        "__tests__",
        "fixtures",
        "tmp",
        "logs",
        "artifacts",
        "worktrees",
        "runs",
        "lumon",
        ".lumon",
        "repos",
        "manifest.json",
        "workspace.toml",
        ".ssh",
        ".aws",
        ".npmrc",
        ".netrc",
        ".pypirc",
        ".auth",
        ".envrc",
        "env",
        ".docker",
        ".kube",
        ".gnupg",
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        "id_dsa",
        ".idea",
        ".vscode",
    }
)
_SKIP_PATTERN = re.compile(
    r"secret|credential|password|private[-_]?key|webhook|feishu|lark[-_.]?bot|"
    r"^\.env|^env\.|\.env(?:\.|$)|(?:^|[-_.])platforms?\.(?:json|toml|ya?ml)|^\.coverage\.|"
    r"^test_.*\.py$|_test\.py$|\.(?:spec|test)\.[cm]?[jt]sx?$|"
    r"\.(?:key|pem|p12|pfx)(?:[._-]|$)|"
    r"(?:^|[-_.])(?:token|apikey|api_key|keystore)(?:$|[-_.])|"
    r"\.(?:py[co]|log|tmp|bak|swp|key|pem|p8|p12|pfx|jks|der|crt|kdbx|gpg|enc|encrypted|"
    r"sqlite3?|db)$|~$"
)
_RISKS = (
    ("encrypted Workspace settings", r"lumon:v\d+:"),
    ("bot configuration", r"(?m)^\s*\[(?:feishu|lark)(?:[_\-.](?:bot|webhook|agent))?\]"),
    ("private key", r"-----BEGIN [A-Z0-9 -]*PRIVATE KEY[ -]"),
    ("URL credentials", r"\b[a-z][a-z0-9+.-]*://[^\s/?#@]+@"),
    ("webhook URL", r"https?://(?:(?:web)?hooks?\.|[^\s<>\"']*?/(?:web)?hooks?(?:[/?#._-]|$))"),
    ("personal home path", r"(?:/(?:Users|home)/|[a-z]:\\Users\\)[a-z0-9._-]+"),
    ("Bearer token", r"\bBearer[ \t]+[a-z0-9._~+/=-]+"),
    ("authorization header", r"\bauthorization['\"]?\s*[:=]\s*['\"]?(?:basic|token)\s+[\w+/=.-]+"),
    (
        "API token",
        r"\b(?:gh[pousr]_|github_pat_|glpat-|sk[-_]|xox[baprs]-|AIza)[a-z0-9_-]{8,}"
        r"|\b(?:AKIA|ASIA)[a-z0-9]{16}\b"
        r"|\beyJ[a-z0-9_-]{8,}\.[a-z0-9_-]+\.[a-z0-9_-]+",
    ),
    (
        "credential assignment",
        r"""(?:\b|_)(?:api[-_ ]?(?:key|token)|(?:access|auth|refresh|bot|app)[-_ ]?token|"""
        r"""token|password|passwd|(?:client[-_ ]?|app[-_ ]?)?secret|(?:private|secret)[-_ ]?key|"""
        r"""secret[-_ ]?access[-_ ]?key|"""
        r"""webhook(?:[-_ ]?url)?|(?:feishu|lark)[-_ ]?app[-_ ]?id)\b['"]?[ \t]*[:=][ \t]*"""
        r"""(?:"""
        r"""['"](?!\$\{?[a-z_])[^'"\r\n]{4,}['"]"""
        r"""|(?!(?:os\.(?:getenv|environ)|process\.env|System\.getenv|"""
        r"""none|null|true|false|undefined|str|int|bool|dict|list)\b)"""
        r"""[a-z0-9+_./~!@%#-]+(?=$|[\s,;}\])#])"""
        r""")""",
    ),
)
_CHECKS = tuple((reason, re.compile(pattern, re.IGNORECASE)) for reason, pattern in _RISKS)


def excluded_name(name: str) -> bool:
    normalized = name.casefold()
    return normalized in _SKIP_NAMES or bool(_SKIP_PATTERN.search(normalized))


def safe_relative_path(name: str) -> bool:
    path = PurePosixPath(name)
    return (
        bool(path.parts)
        and not path.is_absolute()
        and ".." not in path.parts
        and name == path.as_posix()
        and all(part.casefold() != ".git" for part in path.parts)
        and not re.search(r"[\\:\x00-\x1f\x7f]", name)
    )


def check_text(path: str, content: str) -> None:
    """Check the final text as well as common URL and JSON escapes."""

    if "\x00" in content:
        raise PreflightError(f"{path}: binary content cannot be verified.")
    normalized = unquote(content.replace(r"\/", "/").replace("\\\\", "\\"))
    for reason, pattern in _CHECKS:
        if pattern.search(content) or (normalized != content and pattern.search(normalized)):
            raise PreflightError(f"{path}: export blocked by {reason}.")


def check_path(path: str) -> None:
    if not safe_relative_path(path):
        raise PreflightError("Unsafe export file name.")
    check_text("Export file name", path)
