"""Preview and publish a single, checked snapshot without walking the target tree."""

from __future__ import annotations

import fcntl
import gzip
import hashlib
import io
import json
import os
import re
import tarfile
import unicodedata
import zlib
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

from lumon.errors import InvalidInputError, PreflightError
from lumon.tools.storage import atomic_write
from lumon.workspace.export_safety import check_path, check_text, excluded_name

_INDEX = ".workspace-export.json"


@dataclass(frozen=True, slots=True)
class ExportFile:
    path: str
    content: bytes = field(repr=False)
    mode: int = 0o644

    def __post_init__(self) -> None:
        check_path(self.path)
        try:
            check_text(self.path, self.content.decode("utf-8"))
        except UnicodeDecodeError as exc:
            raise PreflightError(f"{self.path}: cannot verify non-UTF-8 content.") from exc

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.content).hexdigest()


@dataclass(frozen=True, slots=True)
class ExportReport:
    dry_run: bool
    create: tuple[str, ...]
    update: tuple[str, ...]
    remove: tuple[str, ...]
    unchanged: tuple[str, ...]
    safe: bool = True


@dataclass(frozen=True, slots=True)
class WorkspaceExport:
    source: Path
    files: tuple[ExportFile, ...]

    def _indexed(self) -> dict[str, ExportFile]:
        if any(not _managed_path(item.path) for item in self.files):
            raise PreflightError("File outside the allowed export paths.")
        _check_collisions([item.path for item in self.files])
        files = {item.path: item for item in sorted(self.files, key=lambda item: item.path)}
        hashes = {name: item.digest for name, item in files.items()}
        index = json.dumps({"version": 1, "files": hashes}, indent=2, ensure_ascii=False)
        files[_INDEX] = ExportFile(_INDEX, (index + "\n").encode())
        return files

    def archive_bytes(self) -> bytes:
        """Use only scanned bytes, with no operator, source path or timestamps."""

        return _pack(self._indexed())

    def publish(
        self, *, output: Path | None = None, archive: Path | None = None, dry_run: bool = False
    ) -> ExportReport:
        if not dry_run and output is None and archive is None:
            raise InvalidInputError("Specify an output directory or a .tar.gz archive.")
        files = self._indexed()
        try:
            directory = _destination(output, self.source) if output is not None else None
            package = _destination(archive, self.source) if archive is not None else None
            if directory is not None and directory.exists() and not directory.is_dir():
                raise PreflightError("Export output must be a directory.")
            if package is not None:
                _check_archive(package, directory)
            with _output_lock(directory, dry_run):
                previous = _read_index(directory) if directory else {}
                if package and directory and package.is_relative_to(directory):
                    relative = package.relative_to(directory).as_posix()
                    if relative in files or relative in previous:
                        raise PreflightError("Cannot replace a managed file with an archive.")
                report = _plan(directory, files, previous, dry_run)
                if not dry_run:
                    _publish(directory, files, report, package)
                return report
        except OSError as exc:
            raise PreflightError("Cannot access the export destination.") from exc


def _pack(files: dict[str, ExportFile]) -> bytes:
    buffer = io.BytesIO()
    with gzip.GzipFile(fileobj=buffer, mode="wb", mtime=0) as compressed:
        with tarfile.open(fileobj=compressed, mode="w") as archive:
            # The first member identifies generated archives on subsequent exports.
            for name in (_INDEX, *sorted(files.keys() - {_INDEX})):
                item = files[name]
                member = tarfile.TarInfo(item.path)
                member.size = len(item.content)
                member.mode = item.mode
                archive.addfile(member, io.BytesIO(item.content))
    return buffer.getvalue()


def _destination(path: Path, source: Path) -> Path:
    try:
        expanded = path.expanduser()
        if expanded.is_symlink():
            raise PreflightError("Export destination cannot be a symbolic link.")
        target = expanded.resolve()
    except (ValueError, RuntimeError) as exc:
        raise InvalidInputError("Invalid export destination.") from exc
    if any(part.casefold() == ".git" for part in target.parts):
        raise PreflightError("Cannot export inside .git.")
    if target.is_relative_to(source) or source.is_relative_to(target):
        raise PreflightError("The export destination must be separate from the source Workspace.")
    return target


def _check_archive(path: Path, directory: Path | None) -> None:
    if not path.name.endswith(".tar.gz") or (path.exists() and not path.is_file()):
        raise InvalidInputError("Specify a .tar.gz archive file.")
    if directory is not None and directory.is_relative_to(path):
        raise PreflightError("The archive cannot contain the output directory.")
    if path.exists():
        try:
            with gzip.open(path, "rb") as handle:
                first = tarfile.TarInfo.frombuf(handle.read(512), "utf-8", "strict")
        except (EOFError, gzip.BadGzipFile, tarfile.HeaderError, UnicodeError, zlib.error) as exc:
            raise PreflightError("Cannot replace an unmanaged archive.") from exc
        if first.name != _INDEX or not first.isfile():
            raise PreflightError("Cannot replace an unmanaged archive.")


@contextmanager
def _output_lock(directory: Path | None, dry_run: bool) -> Generator[None]:
    """Serialize CLI and Dashboard writes without leaving lock files in Git."""

    if dry_run or directory is None:
        yield
        return
    directory.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def _check_collisions(paths: list[str]) -> None:
    seen: set[str] = set()
    for name in paths:
        key = unicodedata.normalize("NFC", name).casefold()
        if key in seen:
            raise PreflightError(f"Conflicting export paths: {name}")
        seen.add(key)


def _file_at(directory: Path, name: str) -> Path:
    """Check every component, including missing targets behind dangling symlinks."""

    path = directory
    for part in Path(name).parts:
        path /= part
        if path.is_symlink():
            raise PreflightError(f"{name}: symbolic link in export destination.")
        if path != directory / name and path.exists() and not path.is_dir():
            raise PreflightError(f"{name}: expected a directory.")
    if path.exists() and not path.is_file():
        raise PreflightError(f"{name}: expected a regular file.")
    return path


def _managed_path(name: str) -> bool:
    if name in {"README.md", "AGENTS.md"}:
        return True
    if re.fullmatch(r"\.agents/skills/[a-z0-9][a-z0-9._-]{0,63}/SKILL\.md", name):
        return True
    parts = Path(name).parts
    return (
        len(parts) >= 2
        and parts[0] in {"bin", "scripts"}
        and not any(excluded_name(part) for part in parts)
    )


def _read_index(directory: Path) -> dict[str, str]:
    path = _file_at(directory, _INDEX)
    if not path.exists():
        return {}
    invalid = PreflightError(f"Invalid {_INDEX}. No files were changed.")
    try:
        payload: object = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, RecursionError) as exc:
        raise invalid from exc
    if not isinstance(payload, dict):
        raise invalid
    index = cast(dict[str, object], payload)
    entries = index.get("files")
    if (
        set(index) != {"version", "files"}
        or index.get("version") != 1
        or not isinstance(entries, dict)
    ):
        raise invalid
    hashes: dict[str, str] = {}
    for name, digest in cast(dict[str, object], entries).items():
        check_path(name)
        if (
            not _managed_path(name)
            or not isinstance(digest, str)
            or not re.fullmatch(r"[a-f0-9]{64}", digest)
        ):
            raise invalid
        hashes[name] = digest
    if not {"AGENTS.md", "README.md"} <= hashes.keys():
        raise invalid
    return hashes


def _plan(
    directory: Path | None,
    files: dict[str, ExportFile],
    previous: dict[str, str],
    dry_run: bool,
) -> ExportReport:
    create: list[str] = []
    update: list[str] = []
    remove: list[str] = []
    unchanged: list[str] = []
    paths = sorted(files.keys() | previous.keys())
    _check_collisions(paths)
    for name in paths:
        path = _file_at(directory, name) if directory else None
        item = files.get(name)
        if path is None or not path.exists():
            if item:
                create.append(name)
            continue
        if name != _INDEX and name not in previous:
            raise PreflightError(f"{name}: refusing to overwrite an unmanaged file.")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if name != _INDEX and digest != previous[name]:
            raise PreflightError(f"{name}: exported file was modified locally.")
        if item is None:
            remove.append(name)
        elif digest != item.digest or (path.stat().st_mode & 0o777) != item.mode:
            update.append(name)
        else:
            unchanged.append(name)
    return ExportReport(dry_run, tuple(create), tuple(update), tuple(remove), tuple(unchanged))


def _publish(
    directory: Path | None, files: dict[str, ExportFile], report: ExportReport, package: Path | None
) -> None:
    archive_bytes = _pack(files) if package else None
    with ExitStack() as rollback:
        if directory is not None:
            for name in report.remove:
                path = _file_at(directory, name)
                _save_original(path, rollback)
                path.unlink()
            _write_changes(directory, files, report, rollback)
        if package is not None and archive_bytes is not None:
            try:
                atomic_write(package, archive_bytes)
            except PreflightError as exc:
                raise PreflightError("Cannot write the Workspace archive.") from exc
        rollback.pop_all()
    if directory is not None:
        for name in report.remove:
            _prune_empty_parents(directory, name)


def _write_changes(
    directory: Path, files: dict[str, ExportFile], report: ExportReport, rollback: ExitStack
) -> None:
    # The ownership index comes last, after the files it describes.
    create = set(report.create)
    update = set(report.update)
    for name, item in files.items():
        if name not in create and name not in update:
            continue
        path = _file_at(directory, name)
        if name in update:
            _save_original(path, rollback)
        elif path.exists():
            raise PreflightError(f"{name}: file appeared after preview.")
        try:
            atomic_write(path, item.content, item.mode)
        except PreflightError as exc:
            raise PreflightError(f"{name}: cannot write the exported file.") from exc
        if name in create:
            rollback.callback(path.unlink, missing_ok=True)


def _save_original(path: Path, rollback: ExitStack) -> None:
    rollback.callback(atomic_write, path, path.read_bytes(), path.stat().st_mode & 0o777)


def _prune_empty_parents(directory: Path, name: str) -> None:
    parent = (directory / name).parent
    while parent != directory:
        try:
            parent.rmdir()
        except OSError:
            # Siblings, including untracked files, belong to the user.
            break
        parent = parent.parent
