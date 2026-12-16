"""Collect user-facing Codex questions separately from transient assistant messages."""

from __future__ import annotations

import re
from dataclasses import dataclass
from string import ascii_uppercase
from typing import cast

from lumon.tools.safety import sanitize_output

_CONTROL = re.compile(r"<lumon-(flow|progress)>.*?</lumon-\1>", re.IGNORECASE | re.DOTALL)
_OPTION_LABEL = re.compile(r"^(?:[A-Z][.．、:：)）|｜]|[(（][A-Z][)）])\s*")


@dataclass(frozen=True, slots=True)
class Question:
    title: str
    options: tuple[str, ...]


def _visible_text(field: object) -> str:
    if not isinstance(field, str):
        return ""
    return sanitize_output(_CONTROL.sub("", field).strip())


def parse_questions(raw: object) -> tuple[Question, ...]:
    """Read only the public title and option strings from an agentMessage."""
    if not isinstance(raw, list):
        return ()
    questions: list[Question] = []
    for entry in cast(list[object], raw):
        if not isinstance(entry, dict):
            continue
        fields = cast(dict[str, object], entry)
        title = _visible_text(fields.get("title"))
        if not title:
            continue
        options = fields.get("options")
        choices: list[str] = []
        if isinstance(options, list):
            for option in cast(list[object], options):
                if text := _visible_text(option):
                    choices.append(text)
        questions.append(Question(title, tuple(choices)))
    return tuple(questions)


def _choice(index: int, text: str) -> str:
    if _OPTION_LABEL.match(text) or index >= len(ascii_uppercase):
        return f"- {text}"
    return f"- {ascii_uppercase[index]}. {text}"


def _complete_choices(section: str, question: Question) -> str:
    """Fill gaps in a repeated question without rewriting the model's Markdown."""
    lines = section.split("\n")
    insert_at = 1  # The first line contains the rest of the question heading.
    added = 0
    for index, option in enumerate(question.options):
        label = _OPTION_LABEL.sub("", option) or option
        match = re.search(rf"(?<!\w){re.escape(label)}(?!\w)", section)
        if match is None:
            lines.insert(insert_at, _choice(index, option))
            insert_at += 1
            added += 1
        else:
            end_line = section.count("\n", 0, match.end()) + added
            insert_at = max(insert_at, end_line + 1)
    return "\n".join(lines)


def include_questions(questions: list[Question], answer: str | None) -> str | None:
    """Keep the last answer and supply any choices it did not repeat."""
    if not questions:
        return answer
    body = _CONTROL.sub("", answer or "").strip()
    pending: list[str] = []
    unique = dict.fromkeys(questions)
    for question in unique:
        title = question.title
        before, found, after = body.partition(title)
        if not found:
            choices = [_choice(i, text) for i, text in enumerate(question.options)]
            pending.append("\n".join([title, *choices]))
            continue
        # Several questions can share the same choices. Check only this question's section.
        end = min((after.index(q.title) for q in unique if q.title in after), default=len(after))
        body = before + title + _complete_choices(after[:end], question) + after[end:]
    return "\n\n".join(part for part in [*pending, body] if part) or None
