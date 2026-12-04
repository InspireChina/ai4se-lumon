"""Load and validate the sequence diagram that guides Auto Test planning."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

from lumon.errors import InvalidInputError, PreflightError
from lumon.flows.catalog import FlowCatalog

WORKFLOW_ID = "auto-test-case-generation"
MAX_SOURCE_LENGTH = 16_000
_MAX_LINES = 240
_PARTICIPANT = r'(?:[A-Za-z_][A-Za-z0-9_]*|"[^"]+")'
_DECLARATION = re.compile(
    rf"(?:actor|participant|boundary|control|entity|database|collections|queue)\s+"
    rf"{_PARTICIPANT}(?:\s+as\s+{_PARTICIPANT})?"
)
_MESSAGE = re.compile(
    rf"{_PARTICIPANT}\s*(?:<-->|<->|<<--|<<-|<--|<-|-->>|->>|-->x|->x|-->|->)[+-]?\s*{_PARTICIPANT}\s*:\s*\S.*"
)
_NOTE = re.compile(
    rf"(note|rnote|hnote)\s+(?:over|left of|right of)\s+{_PARTICIPANT}"
    rf"(?:\s*,\s*{_PARTICIPANT})?(?:\s*:\s*(\S.*))?"
)
_DECORATION = re.compile(
    rf"(?:title\s+\S.*|==\s*\S.*?\s*==|autonumber(?:\s+(?:stop|resume|[0-9]+))?"
    rf"|hide footbox|(?:activate|deactivate)\s+{_PARTICIPANT}|return(?:\s*:\s*.*|\s+.*)?)"
)
_BLOCK = re.compile(r"(alt|opt|loop|group|par|critical|break)(?:\s+.+)?")
_ELSE = re.compile(r"else(?:\s+.+)?")
_NOTE_END = re.compile(r"end\s*(note|rnote|hnote)")
_EXTERNAL_MARKUP = re.compile(r"<\s*img\b|%[a-z_][a-z0-9_]*\s*\(", re.I)


@dataclass(frozen=True, slots=True)
class WorkflowDiagram:
    source: str
    saved: bool

    @property
    def revision(self) -> str:
        return hashlib.sha256(f"{self.saved}:{self.source}".encode()).hexdigest()


def read_workflow(workspace: Path) -> WorkflowDiagram:
    """Return the saved diagram, or the built-in sequence when it is absent."""

    catalog = FlowCatalog(workspace)
    source = catalog.read_sequence(WORKFLOW_ID, max_bytes=MAX_SOURCE_LENGTH * 4)
    if source is not None:
        return WorkflowDiagram(source, saved=True)
    default = Path(__file__).with_name("case_generation.puml").read_text(encoding="utf-8")
    return WorkflowDiagram(default, saved=False)


def save_workflow(workspace: Path, source: str, revision: str) -> WorkflowDiagram:
    """Save a valid sequence if its source revision matches the open editor."""

    validate_workflow(source)
    if revision != read_workflow(workspace).revision:
        raise PreflightError("The Auto Test workflow changed. Reopen it before saving.")
    FlowCatalog(workspace).save_sequence(WORKFLOW_ID, source)
    return WorkflowDiagram(source, saved=True)


def reset_workflow(workspace: Path, revision: str) -> WorkflowDiagram:
    """Restore the built-in workflow if the editor revision is current."""
    if revision != read_workflow(workspace).revision:
        raise PreflightError("The Auto Test workflow changed. Reopen it before resetting.")
    FlowCatalog(workspace).delete_sequence(WORKFLOW_ID)
    return read_workflow(workspace)


def validate_workflow(source: str) -> str:
    """Validate a local sequence and return the source without editor comments."""

    try:
        source.encode()
    except UnicodeEncodeError as exc:
        raise InvalidInputError("The workflow must contain valid UTF-8 text.") from exc
    lines = source.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if len(source) > MAX_SOURCE_LENGTH or len(lines) > _MAX_LINES:
        raise InvalidInputError("The workflow diagram is too large.")
    statements = [(number, line.strip()) for number, line in enumerate(lines, 1) if line.strip()]
    if not statements or statements[0][1] != "@startuml" or statements[-1][1] != "@enduml":
        raise InvalidInputError("Start the diagram with @startuml and finish with @enduml.")
    _validate_statements(statements[1:-1])
    return _strip_comments(lines)


def _strip_comments(lines: list[str]) -> str:
    kept: list[str] = []
    note_kind: str | None = None
    for line in lines:
        statement = line.strip()
        if note_kind:
            kept.append(line)
            if (end := _NOTE_END.fullmatch(statement)) and end[1] == note_kind:
                note_kind = None
        elif not statement.startswith("'"):
            kept.append(line)
            if (note := _NOTE.fullmatch(statement)) and note[2] is None:
                note_kind = note[1]
    return "\n".join(kept)


def _validate_safety(number: int, line: str) -> None:
    if "\0" in line or _EXTERNAL_MARKUP.search(line):
        raise InvalidInputError(f"Images and preprocessing are unavailable on line {number}.")
    if line.startswith("!"):
        raise InvalidInputError(
            f"Line {number}: PlantUML preprocessing directives are unavailable."
        )


def _validate_block(number: int, line: str, blocks: list[tuple[str, int]]) -> bool:
    if match := _BLOCK.fullmatch(line):
        blocks.append((match[1], number))
    elif _ELSE.fullmatch(line):
        if not blocks or blocks[-1][0] not in {"alt", "par"}:
            raise InvalidInputError(f"Line {number}: 'else' outside alt or par.")
    elif line == "end":
        if not blocks:
            raise InvalidInputError(f"Line {number}: Unmatched 'end'.")
        blocks.pop()
    else:
        return False
    return True


def _validate_note_end(number: int, line: str, note: tuple[str, int]) -> bool:
    end = _NOTE_END.fullmatch(line)
    if not end:
        return False
    if end[1] != note[0]:
        raise InvalidInputError(f"Line {number}: Mismatched note ending.")
    return True


def _validate_statement(
    number: int, line: str, blocks: list[tuple[str, int]]
) -> tuple[tuple[str, int] | None, bool]:
    if line.startswith("'"):
        return None, False
    if _NOTE_END.fullmatch(line):
        raise InvalidInputError(f"Line {number}: Unmatched 'end note'.")
    if match := _NOTE.fullmatch(line):
        note = (match[1], number) if match[2] is None else None
        return note, False
    if _validate_block(number, line, blocks):
        return None, False
    if _MESSAGE.fullmatch(line):
        return None, True
    if not any(rule.fullmatch(line) for rule in (_DECLARATION, _DECORATION)):
        raise InvalidInputError(f"Unsupported PlantUML sequence statement on line {number}.")
    return None, False


def _validate_statements(statements: list[tuple[int, str]]) -> None:
    blocks: list[tuple[str, int]] = []
    note: tuple[str, int] | None = None
    has_message = False
    for number, line in statements:
        _validate_safety(number, line)
        if note:
            if _validate_note_end(number, line, note):
                note = None
            continue
        note, is_message = _validate_statement(number, line, blocks)
        has_message = has_message or is_message
    _validate_completion(note, blocks, has_message)


def _validate_completion(
    note: tuple[str, int] | None, blocks: list[tuple[str, int]], has_message: bool
) -> None:
    if note:
        raise InvalidInputError(f"Line {note[1]}: Unclosed note block.")
    if blocks:
        raise InvalidInputError(f"Line {blocks[-1][1]}: Unclosed sequence block.")
    if not has_message:
        raise InvalidInputError("Add at least one message between participants.")
