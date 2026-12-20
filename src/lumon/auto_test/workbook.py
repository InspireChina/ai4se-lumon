"""Read existing Dashboard reports and Jira reference spreadsheets."""

from __future__ import annotations

from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

from lumon.auto_test.diagnostics import report_text
from lumon.auto_test.model import Record
from lumon.errors import PreflightError

_SHEETS = (("Test Cases", "ABCDEFGHIJKLMNO"), ("Evidence", "ABCDEFGHIJ"))
_XML_NS = {"": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
_PREVIEW_LIMIT = 16 * 1024 * 1024


class WorkbookSheet(Record):
    name: str
    rows: tuple[tuple[str, ...], ...]


def read_workbook_preview(path: Path) -> tuple[WorkbookSheet, ...]:
    try:
        if path.stat().st_size > _PREVIEW_LIMIT:
            raise ValueError("Workbook too large.")
        with ZipFile(path) as book:
            shared = _read_xml(book, "xl/sharedStrings.xml")
            strings = tuple(
                "".join(text.text or "" for text in item.findall("t", _XML_NS)) for item in shared
            )
            return tuple(
                WorkbookSheet(
                    name=name,
                    rows=_preview_rows(
                        _read_xml(book, f"xl/worksheets/sheet{index}.xml"), columns, strings
                    ),
                )
                for index, (name, columns) in enumerate(_SHEETS, 1)
            )
    except (
        BadZipFile,
        ET.ParseError,
        OSError,
        ValueError,
        KeyError,
        IndexError,
        RuntimeError,
    ) as exc:
        raise PreflightError("Unable to preview the Auto Test workbook.") from exc


def _read_xml(book: ZipFile, name: str) -> ET.Element:
    info = book.getinfo(name)
    if info.file_size > _PREVIEW_LIMIT:
        raise ValueError("Worksheet too large.")
    xml = book.read(info).decode("utf-8")
    if "<!DOCTYPE" in xml:
        raise ValueError("Unsupported worksheet XML.")
    return ET.fromstring(xml)


def _preview_rows(
    sheet: ET.Element, columns: str, strings: tuple[str, ...]
) -> tuple[tuple[str, ...], ...]:
    # shortcut: reads Lumon's two generated sheets, use a full reader for other workbook formats.
    rows: list[tuple[str, ...]] = []
    for row in sheet.findall("sheetData/row", _XML_NS):
        values: dict[str, str] = {}
        for cell in row.findall("c", _XML_NS):
            column = cell.attrib["r"].rstrip("0123456789")
            values[column] = report_text(_cell_value(cell, strings))
        rows.append(tuple(values.get(column, "") for column in columns))
    return tuple(rows)


def _cell_value(cell: ET.Element, strings: tuple[str, ...]) -> str:
    value = cell.findtext("v", "", _XML_NS)
    if cell.get("t") == "s":
        return strings[int(value)]
    if cell.get("t") == "inlineStr":
        return "".join(piece.text or "" for piece in cell.findall(".//t", _XML_NS))
    return value


def read_reference_workbook(path: Path, *, limit: int) -> str:
    """Read bounded cell text without calculating formulas or following workbook links."""

    try:
        with ZipFile(path) as book:
            names = set(book.namelist())
            strings = ()
            if "xl/sharedStrings.xml" in names:
                shared = _read_xml(book, "xl/sharedStrings.xml")
                strings = tuple(
                    "".join(piece.text or "" for piece in item.findall(".//t", _XML_NS))
                    for item in shared
                )
            return _reference_rows(book, names, strings, limit=limit)
    except (
        BadZipFile,
        ET.ParseError,
        OSError,
        ValueError,
        KeyError,
        IndexError,
        RuntimeError,
    ) as exc:
        raise PreflightError("Unable to read the Jira reference workbook.") from exc


def _reference_rows(book: ZipFile, names: set[str], strings: tuple[str, ...], *, limit: int) -> str:
    parts: list[str] = []
    remaining = limit
    for index in range(1, 13):
        name = f"xl/worksheets/sheet{index}.xml"
        if name not in names:
            break
        sheet = _read_xml(book, name)
        for row in sheet.findall("sheetData/row", _XML_NS)[:200]:
            cells = [_cell_value(cell, strings).strip() for cell in row.findall("c", _XML_NS)]
            line = " | ".join(cell for cell in cells if cell)
            if line:
                parts.append(line[:remaining])
                remaining -= len(line) + 1
            if remaining <= 0:
                return "\n".join(parts)
    return "\n".join(parts)
