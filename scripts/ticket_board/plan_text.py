"""No value of a project's plan holds a line break or another control character (SYRD-1143).

A plan's values are written into the units, grants, rules and scripts root installs, most of them one value to a line.
A name, path, account, database or URL never needs a control character, so a plan that holds one anywhere is refused
as it is built or read, whichever document it came from, before anything is rendered from it.

A tab is let through: it ends no line in any of those files, and an older release let one into a project's name.

`workflow` is not looked at: it is the project's workflow document, whose prompts are text of several lines. It has its
own validation and is written only as quoted SQL and JSON.
"""

from __future__ import annotations

import unicodedata
from typing import Any, Iterator, Mapping

FREE_TEXT_FIELDS = frozenset({"workflow"})


def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for key, item in value.items():
            yield from _strings(key)
            yield from _strings(item)
    elif isinstance(value, (list, tuple, set, frozenset)):
        for item in value:
            yield from _strings(item)
    elif value is not None and not isinstance(value, (bool, int, float)):
        yield str(value)  # a path


def control_character_fields(plan: Mapping[str, Any]) -> list[str]:
    """The fields of `plan` that hold a control character but a tab, or a line or paragraph separator, in order."""
    return [str(name) for name, value in plan.items() if name not in FREE_TEXT_FIELDS and any(
        char != "\t" and unicodedata.category(char) in ("Cc", "Zl", "Zp") for text in _strings(value) for char in text)]


def refuse_control_characters(plan: Mapping[str, Any], *, where: str = "the plan") -> None:
    fields = control_character_fields(plan)
    if fields:
        raise SystemExit(f"switchyard: {where} has a line break or another control character in "
                         f"{', '.join(ascii(name) if not name.isidentifier() else name for name in fields)}; no plan "
                         "value may hold one. Nothing was changed.")
