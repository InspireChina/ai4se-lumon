"""Render packaged Auto Test instructions independently of workspace input."""

import json
import re
from functools import cache
from importlib.resources import files
from string import Template

from lumon.errors import PreflightError


def parse_prompt_templates(group: str, markdown: str) -> dict[str, Template]:
    preamble, *sections = re.split(r"^##[ \t]+", markdown, flags=re.MULTILINE)
    if preamble.strip() or not sections:
        raise PreflightError(f"Expected Auto Test template headings in {group}.md.")

    templates: dict[str, Template] = {}
    for section in sections:
        heading, _, body = section.partition("\n")
        name = heading.strip()
        if not name.isidentifier():
            raise PreflightError(f"Invalid Auto Test template heading in {group}.md.")
        key = f"{group}.{name}"
        if key in templates:
            raise PreflightError(f"Duplicate Auto Test template: {key}.")
        if not body.strip():
            raise PreflightError(f"Empty Auto Test template: {key}.")
        # Only the first blank line is Markdown spacing. Fragments can start with a newline.
        template = Template(body.removeprefix("\n").rstrip("\n"))
        if not template.is_valid():
            raise PreflightError(f"Invalid Auto Test placeholders: {key}.")
        templates[key] = template
    return templates


@cache
def _templates() -> dict[str, Template]:
    templates: dict[str, Template] = {}
    for resource in files("lumon.auto_test").joinpath("templates").iterdir():
        if not resource.name.endswith(".md"):
            continue
        group = resource.name.removesuffix(".md")
        try:
            markdown = resource.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise PreflightError(f"Cannot read Auto Test templates in {resource.name}.") from exc
        templates.update(parse_prompt_templates(group, markdown))
    return templates


def render_prompt(key: str, **values: str) -> str:
    """Substitute once so that evidence and fixture placeholders stay literal."""
    try:
        template = _templates()[key]
    except KeyError as exc:
        raise PreflightError(f"Missing Auto Test template: {key}.") from exc
    if set(template.get_identifiers()) != values.keys():
        raise PreflightError(f"Incorrect variables for Auto Test template: {key}.")
    return template.substitute(values)


def render_context(key: str, **fields: object) -> str:
    """Encode each data slot as one JSON value before substituting it into trusted text."""
    return render_prompt(
        key,
        **{
            name: json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            for name, value in fields.items()
        },
    )
