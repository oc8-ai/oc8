"""B5 -- human-readable previews. The posture of a call no rule decides is
`oc8.guardrails.runtime.basic_posture`."""

from __future__ import annotations

from typing import Any


def strip_justification(arguments: dict[str, Any]) -> tuple[dict[str, Any], str]:
    args = dict(arguments)
    justification = str(args.pop("justification", "") or "")
    return args, justification


class _Safe(dict[str, str]):
    def __missing__(self, key: str) -> str:
        return ""


def render_preview(
    *,
    tool: str,
    connection: str,
    arguments: dict[str, Any],
    template: str | None,
    record: str,
) -> str:
    # A call with no record (a send) would read "... on ?".
    text = template or (
        "Allow {connection} to run {tool} on {record}?"
        if record.strip()
        else "Allow {connection} to run {tool}?"
    )
    values = _Safe({key: str(value) for key, value in arguments.items()})
    values.update(connection=connection, tool=tool, record=record)
    return text.format_map(values)
