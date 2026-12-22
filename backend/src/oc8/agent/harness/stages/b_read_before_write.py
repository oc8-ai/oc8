"""B2 -- require an entity read before a write in the same run."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from oc8.agent.harness.state import EntityRef, Ledger


def entity_key(connection: str, kind: str, id: str) -> str:
    return f"{connection}/{kind}/{id}"


def note_access(
    ledger: Ledger,
    *,
    connection: str,
    kind: str,
    id: str,
    label: str,
    step_no: int,
    wrote: bool,
    tool: str,
    exempt_unverified: bool = False,
) -> None:
    key = entity_key(connection, kind, id)
    entity = ledger.entities.setdefault(
        key,
        EntityRef(connection=connection, kind=kind, id=id, label=label),
    )
    if label:
        entity.label = label

    if wrote:
        entity.last_write_step = step_no
        if tool not in entity.write_tools:
            entity.write_tools.append(tool)
        if not exempt_unverified and key not in ledger.writes_unverified:
            ledger.writes_unverified.append(key)
        return

    if key in ledger.writes_unverified:
        ledger.writes_unverified.remove(key)
    if entity.first_read_step is None:
        entity.first_read_step = step_no
    entity.last_read_step = step_no


def note_accesses(
    ledger: Ledger,
    identities: Sequence[tuple[str, str]],
    *,
    connection: str,
    label: str,
    step_no: int,
    wrote: bool,
    tool: str,
    exempt_unverified: bool = False,
) -> None:
    """`note_access` for every record a call named. `label` describes the
    call, so it names a record only when there is one."""
    for kind, id in identities:
        known = entity_key(connection, kind, id) in ledger.entities
        note_access(
            ledger,
            connection=connection,
            kind=kind,
            id=id,
            label=label if len(identities) == 1 else "" if known else f"{kind} {id}",
            step_no=step_no,
            wrote=wrote,
            tool=tool,
            exempt_unverified=exempt_unverified,
        )


def read_before_write_denial(
    *,
    tool: str,
    tier: str,
    identity: tuple[str, str] | None,
    ledger: Ledger,
    connection: str,
    config: dict[str, Any] | None,
    label: str,
    identities: Sequence[tuple[str, str]] = (),
) -> str | None:
    """Return the deny text, or None to allow. `identities`: every record of
    a call that changes several; each of them has to be read first."""
    cfg = config or {}
    named = [*identities, *([identity] if identity is not None else [])]
    if cfg.get("read_before_write", True) is False or not named or tier == "read":
        return None
    # Creates name a record that does not exist yet (e.g. calendar_create_event
    # keyed on `start` for outward-once). Requiring a prior read is impossible
    # and blocks booking after a successful free/busy check.
    create_tools = cfg.get("create_tools") or []
    if isinstance(create_tools, list) and tool in create_tools:
        return None

    unread = [
        (kind, id)
        for kind, id in named
        if (entity := ledger.entities.get(entity_key(connection, kind, id))) is None
        or entity.last_read_step is None
    ]
    if not unread:
        return None
    if len(named) == 1:
        kind, id = unread[0]
        what, it = f"{label} ({kind} {id})", "it"
    else:
        what, it = ", ".join(f"{kind} {id}" for kind, id in unread), "each of them"

    lookup_tools = cfg.get("entity_lookup_tools") or []
    # A search names a kind of record, never one (`record_identity`), so it can
    # not satisfy this rule: point at a tool that reads the single record.
    focus = cfg.get("focus_spec")
    searches = (focus.get("search_tools") or []) if isinstance(focus, dict) else []
    readers = [t for t in lookup_tools if t not in searches]
    if readers:
        suggestion = readers[0]
    elif lookup_tools:
        suggestion = "a tool that reads that one record"
    else:
        suggestion = "a search/read tool"
    return (
        f"Precondition not met: you have not read {what} in this run.\n"
        f"Read {it} first — e.g. {suggestion} —\n"
        "then make the change. This is a policy decision, not a tool error."
    )
