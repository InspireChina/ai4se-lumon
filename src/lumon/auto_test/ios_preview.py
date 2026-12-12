"""Load synthetic API data into a disposable React Native simulator build."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import mkdtemp

from lumon.auto_test.diagnostics import Redact
from lumon.auto_test.model import ScreenData
from lumon.auto_test.process import command
from lumon.auto_test.sources import Source, source_file
from lumon.errors import PreflightError

_UNSAFE = re.compile(
    r"(?i)auth|login|logout|password|secret|token|permission|credential|__proto__|prototype|constructor"
)


def _module(root: Path, name: str, folders: set[str], *, messages: bool = False) -> str:
    path = source_file(root, name)
    suffixes = {".json"} if messages else {".js", ".jsx", ".ts", ".tsx"}
    if (
        path is None
        or not re.fullmatch(r"[\w/-]+(?:\.[\w-]+)*", name)
        or not folders.intersection(part.lower() for part in Path(name).parts[:-1])
        or path.suffix not in suffixes
        or _UNSAFE.search(name)
    ):
        raise PreflightError("Select a checked-in, non-authentication screen or API module.")
    return json.dumps("./" + name)


def _entry(root: Path, option: ScreenData) -> str:
    api = _module(root, option.api_module, {"api"})
    screen = _module(root, option.screen, {"screens", "views", "pages"})
    module = (root / option.api_module).read_text()
    for name in (option.query, option.mutation):
        if name and (
            _UNSAFE.search(name)
            or not re.fullmatch(r"[A-Za-z]\w*", name)
            or not re.search(rf"\bexport\s+(?:async\s+function|const)\s+{name}\b", module)
        ):
            raise PreflightError("Select a named data function exported by the API module.")
    overlay = "null"
    if option.overlay:
        dialog = _module(root, option.overlay, {"components", "dialogs"})
        overlay = f"require({dialog}).default"
    messages = "{}"
    if option.messages:
        locale = _module(root, option.messages, {"locales", "i18n", "translations"}, messages=True)
        messages = f"require({locale})"
    splash = ""
    package = source_file(root, "package.json")
    if not package:
        raise PreflightError("The isolated React Native screen needs a root package.json.")
    if '"react-native-bootsplash"' in package.read_text():
        splash = "require('react-native-bootsplash').hide({fade:false});"
    template = Path(__file__).with_suffix(".js").read_text()
    slots = {
        "API": api,
        "SCREEN": screen,
        "OVERLAY": overlay,
        "MESSAGES": messages,
        "HIDE_SPLASH": splash,
    }
    return re.sub(r"__([A-Z_]+)__", lambda match: slots[match[1]], template)


def _manifest(option: ScreenData, redact: Redact) -> str:
    if (
        bool(option.mutation) != bool(option.after)
        or option.mutation == option.query
        or 300 <= option.status < 400
    ):
        raise PreflightError("Use a query and, for a write, a distinct mutation with a readback.")

    def decode(raw: str) -> object:
        return json.loads(raw.replace("{{fixture}}", option.reference))

    try:
        params = decode(option.params)
        if not isinstance(params, dict) or "{{fixture}}" not in option.params:
            raise PreflightError("Bind the route parameters to the synthetic reference.")
        manifest = json.dumps(
            {
                "reference": option.reference,
                "params": params,
                "query": option.query,
                "response": decode(option.response),
                "status": option.status,
                "mutation": option.mutation,
                "after": decode(option.after) if option.after else None,
                "locale": Path(option.messages or "en").stem.replace("_", "-"),
            },
            ensure_ascii=False,
            allow_nan=False,
        )
    except (ValueError, RecursionError):
        raise PreflightError("Use valid JSON for the isolated UI data.") from None
    if redact(manifest) != manifest or _UNSAFE.search(manifest) or "[REDACTED]" in manifest:
        raise PreflightError("The isolated UI data contains restricted values.")
    return manifest


@dataclass(frozen=True, slots=True)
class IosPreview:
    bundle: Path
    manifest: str = field(repr=False)
    mutation: bool

    async def copy_app(self, app: Path) -> Path:
        folder = Path(mkdtemp(dir=self.bundle.parent))
        copy = await asyncio.to_thread(shutil.copytree, app, folder / app.name)
        shutil.copyfile(self.bundle, copy / "main.jsbundle")
        (copy / "lumon-data.json").write_text(self.manifest)
        return copy

    def verify(self, documents: Path) -> None:
        events = documents / "lumon-events"
        calls = events.read_text().splitlines() if events.is_file() else []
        if not calls or calls[0] != "read":
            raise PreflightError("No query reached the isolated API.")
        if self.mutation and (calls.count("write") != 1 or calls[-1] != "read-after"):
            raise PreflightError("The isolated submission and readback were not both observed.")


def validate_preview(root: Path, option: ScreenData, redact: Redact) -> tuple[str, str]:
    return _manifest(option, redact), _entry(root, option)


async def ios_preview(
    source: Source, option: ScreenData, directory: Path, redact: Redact
) -> IosPreview:
    manifest, entry = validate_preview(source.path, option, redact)
    key = hashlib.sha256((source.revision.sha + entry).encode()).hexdigest()
    output = directory / f"preview-{key}"
    bundle = output / "main.jsbundle"
    if not bundle.exists():
        output.mkdir(mode=0o700, parents=True, exist_ok=True)
        checkout = await source.copy_for_build(Path(mkdtemp(dir=output)) / "source")
        isolate_api(checkout / option.api_module)
        await compile_preview(checkout, output, entry)
    return IosPreview(bundle, manifest, bool(option.mutation))


def isolate_api(module: Path) -> None:
    # Do not load live clients, even when a hook imports an entire API barrel.
    for sibling in module.parent.iterdir():
        if sibling.suffix in {".js", ".jsx", ".ts", ".tsx"} and not sibling.is_symlink():
            sibling.write_text("module.exports = {};\n")


async def compile_preview(checkout: Path, output: Path, entry: str) -> None:
    # The entry and CLI flags are fixed. Never evaluate model-provided code on the host.
    with (checkout / "lumon-preview.js").open("x") as file:
        file.write(entry)
    raw = output / "preview.bundle"
    commands = (
        ("env", "YARN_ENABLE_NETWORK=false", "yarn", "install", "--immutable", "--mode=skip-build"),
        (
            "node",
            "node_modules/react-native/cli.js",
            "bundle",
            "--entry-file",
            "lumon-preview.js",
            "--platform",
            "ios",
            "--dev",
            "false",
            "--minify",
            "false",
            "--max-workers",
            "4",
            "--bundle-output",
            str(raw),
        ),
        (
            "node_modules/react-native/sdks/hermesc/osx-bin/hermesc",
            "-O",
            "-emit-binary",
            "-out",
            str(output / "compiled"),
            str(raw),
        ),
    )
    for argv in commands:
        await command(
            argv, cwd=checkout, label="Build the isolated React Native screen", timeout=160
        )
    (output / "compiled").replace(output / "main.jsbundle")
