"""The tools that change something in Odoo.

Everything that can be found wrong is found before the first request that
changes anything, so a refused call has changed nothing. That request is sent
once: no tool repeats it, whatever comes back.

Once Odoo has confirmed a change, nothing that happens afterwards may make it
look like a failure, or the agent would do it again. The names shown in the
result are therefore an extra; when they cannot be read, a `note` says so.
"""

from __future__ import annotations

import asyncio
import html
import time
from typing import Any

from mcp_bridge.arguments import check_record_id, is_record_id, with_context
from mcp_bridge.errors import (
    OdooError,
    OdooMethodDenied,
    OdooMethodMissing,
    OdooRefused,
    WriteOutcomeUnknown,
)
from mcp_bridge.fields import Rows, definitions, rows_by_id, unexpected_answer
from mcp_bridge.module_backend import Backend
from mcp_bridge.values import check_values

MAX_RECORDS = 100
#: The core gives up on a tool call after 180 s, and then nobody learns what
#: was written. One request may take 120 s, so a series of writes starts no
#: new one after this, and the names wait no longer than that.
SERIES_SECONDS = 45.0
NAMES_SECONDS = 10.0

_SUBTYPES = {"note": "mail.mt_note", "comment": "mail.mt_comment"}
_MESSAGE_TYPES = ("comment", "notification")

_now = time.monotonic


async def create_record(
    backend: Backend, model: str, values: dict[str, Any], context: dict[str, Any] | None = None
) -> dict[str, Any]:
    in_context = with_context(context)
    await backend.check_access(model, "create")
    if not values:
        raise OdooRefused("No values provided for record creation")
    await check_values(backend, model, values, "values", new=True)
    answer = await backend.call(model, "create", [values], in_context, write=True)
    (record_id,) = _changed_ids(answer, 1)
    records, note = await _named(backend, model, [record_id], in_context)
    return {
        "success": True,
        "record": records[0],
        "url": backend.record_url(model, record_id),
        "message": f"Successfully created {model} record with ID {record_id}",
        **note,
    }


async def create_records(
    backend: Backend,
    model: str,
    records: list[dict[str, Any]],
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """All in one `create`: Odoo makes every record, or none."""
    in_context = with_context(context)
    if not records:
        raise OdooRefused("No records provided")
    _check_count(len(records))
    for index, values in enumerate(records):
        if not isinstance(values, dict) or not values:
            raise OdooRefused(f"Record {index}: provide a non-empty object of field values")
    await backend.check_access(model, "create")
    for index, values in enumerate(records):
        await check_values(backend, model, values, f"records[{index}]", new=True)
    answer = await backend.call(model, "create", [records], in_context, write=True)
    ids = _changed_ids(answer, len(records))
    created, note = await _named(backend, model, ids, in_context)
    return {
        "success": True,
        "created_count": len(ids),
        "records": [r | {"url": backend.record_url(model, r["id"])} for r in created],
        "message": f"Successfully created {len(ids)} {model} record(s)",
        **note,
    }


async def update_record(
    backend: Backend,
    model: str,
    record_id: int,
    values: dict[str, Any],
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    in_context = with_context(context)
    await backend.check_access(model, "write")
    check_record_id(record_id)
    _check_not_empty(values)
    await check_values(backend, model, values, "values", new=False)
    await _check_record_exists(backend, model, record_id, in_context)
    await backend.call(model, "write", [[record_id], values], in_context, write=True)
    records, note = await _named(backend, model, [record_id], in_context)
    return {
        "success": True,
        "record": records[0],
        "url": backend.record_url(model, record_id),
        "message": f"Successfully updated {model} record with ID {record_id}",
        **note,
    }


async def update_records(
    backend: Backend,
    model: str,
    record_ids: list[int] | None = None,
    values: dict[str, Any] | None = None,
    updates: list[dict[str, Any]] | None = None,
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    in_context = with_context(context)
    if updates is not None:
        if record_ids is not None or values is not None:
            raise OdooRefused("Use either record_ids with values, or updates, not both")
        return await _update_each(backend, model, updates, in_context)
    if record_ids is None or values is None:
        raise OdooRefused("Provide record_ids with values, or updates")
    if not record_ids:
        raise OdooRefused("No record IDs provided")
    _check_not_empty(values)
    for record_id in record_ids:
        check_record_id(record_id)
    ids = list(dict.fromkeys(record_ids))
    _check_count(len(ids))
    await backend.check_access(model, "write")
    await check_values(backend, model, values, "values", new=False)
    await _check_records_exist(backend, model, ids, in_context)
    await backend.call(model, "write", [ids, values], in_context, write=True)
    return await _updated(backend, model, ids, in_context)


async def delete_record(backend: Backend, model: str, record_id: int) -> dict[str, Any]:
    await backend.check_access(model, "unlink")
    check_record_id(record_id)
    await backend.check_access(model, "read")
    query = [[record_id], ["display_name"]]
    rows = rows_by_id(await backend.call(model, "read", query, {}, write=False))
    if record_id not in rows:
        raise _not_found(model, record_id)
    await backend.call(model, "unlink", [[record_id]], {}, write=True)
    name = rows[record_id].get("display_name") or f"ID {record_id}"
    return {
        "success": True,
        "deleted_id": record_id,
        "deleted_name": name,
        "message": f"Successfully deleted {model} record '{name}' (ID: {record_id})",
    }


async def post_message(
    backend: Backend,
    model: str,
    record_id: int,
    body: str,
    subtype: str = "note",
    message_type: str = "comment",
    partner_ids: list[int] | None = None,
    attachment_ids: list[int] | None = None,
    body_is_html: bool = False,
    subject: str | None = None,
) -> dict[str, Any]:
    await backend.check_access(model, "write")
    check_record_id(record_id)
    if not body.strip():
        raise OdooRefused("body must not be empty")
    _check_choice("subtype", subtype, tuple(_SUBTYPES))
    _check_choice("message_type", message_type, _MESSAGE_TYPES)
    for linked_id in [*(partner_ids or []), *(attachment_ids or [])]:
        check_record_id(linked_id)
    if attachment_ids:
        await _check_attachments(backend, attachment_ids)
    await _check_record_exists(backend, model, record_id, {})
    message: dict[str, Any] = {
        "body": body if body_is_html else _as_html(body),
        # Without it, Odoo 17 and later show the tags as text.
        "body_is_html": True,
        "message_type": message_type,
        "subtype_xmlid": _SUBTYPES[subtype],
    }
    if subject:
        message["subject"] = subject
    if partner_ids:
        message["partner_ids"] = partner_ids
    if attachment_ids:
        message["attachment_ids"] = attachment_ids
    try:
        answer = await backend.call(model, "message_post", [record_id], message, write=True)
    except (OdooMethodMissing, OdooMethodDenied) as exc:
        if isinstance(exc, OdooMethodDenied) and "message_ids" in await definitions(backend, model):
            raise
        raise OdooRefused(
            f"Model '{model}' does not support chatter (no mail.thread inheritance)."
        ) from None
    (message_id,) = _changed_ids(answer, 1)
    return {"success": True, "message_id": message_id}


# ---- updates with values of their own ----------------------------------------


async def _update_each(
    backend: Backend, model: str, updates: list[dict[str, Any]], in_context: dict[str, Any]
) -> dict[str, Any]:
    """One `write` after the other, because Odoo has no method for this that
    the module lets through. So it can end half way, and then the result is
    not a success and says what became of every record."""
    started = _now()
    if not updates:
        raise OdooRefused("No updates provided")
    _check_count(len(updates))
    todo: dict[int, dict[str, Any]] = {}
    for index, update in enumerate(updates):
        record_id = update.get("id") if isinstance(update, dict) else None
        values = update.get("values") if isinstance(update, dict) else None
        if type(record_id) is not int or not isinstance(values, dict) or not values:
            raise OdooRefused(f'Update {index}: provide {{"id": <record id>, "values": {{...}}}}')
        check_record_id(record_id)
        if record_id in todo:
            raise OdooRefused(f"Record {record_id} appears more than once")
        todo[record_id] = values
    await backend.check_access(model, "write")
    for index, values in enumerate(todo.values()):
        await check_values(backend, model, values, f"updates[{index}].values", new=False)
    await backend.check_sendable(list(todo.values()))
    ids = list(todo)
    await _check_records_exist(backend, model, ids, in_context)

    written: list[int] = []
    failed: dict[str, Any] | None = None
    for record_id, values in todo.items():
        if _now() - started > SERIES_SECONDS:
            break
        try:
            await backend.call(model, "write", [[record_id], values], in_context, write=True)
        except OdooError as exc:
            unknown = isinstance(exc, WriteOutcomeUnknown)
            outcome = "unknown" if unknown else "not_changed"
            failed = {"id": record_id, "outcome": outcome, "reason": str(exc)}
            break
        written.append(record_id)
    result = await _updated(backend, model, written, in_context)
    if len(written) == len(ids):
        return result
    not_tried = ids[len(written) + (failed is not None) :]
    return result | {
        "success": False,
        "message": _stopped_message(model, written, failed, not_tried),
        "failed": failed,
        "not_tried": not_tried,
    }


def _stopped_message(
    model: str, written: list[int], failed: dict[str, Any] | None, not_tried: list[int]
) -> str:
    total = len(written) + (failed is not None) + len(not_tried)
    parts = [f"Only {len(written)} of {total} {model} records were updated."]
    parts.append(f"Updated: {_listed(written)}.")
    if failed is None:
        parts.append(f"Stopped after {SERIES_SECONDS:g} s, before the call would time out.")
    elif failed["outcome"] == "unknown":
        parts.append(f"Unknown whether updated: {failed['id']}. {failed['reason']}")
    else:
        parts.append(f"Not updated: {failed['id']}. Reason: {failed['reason'].rstrip('.')}.")
    parts.append(f"Not tried: {_listed(not_tried)}.")
    parts.append("Do not send the updated ones again.")
    return " ".join(parts)


def _listed(ids: list[int]) -> str:
    return ", ".join(map(str, ids)) or "none"


# ---- before the change -------------------------------------------------------


def _check_count(count: int) -> None:
    if count > MAX_RECORDS:
        raise OdooRefused(f"Too many records: {count} provided, maximum {MAX_RECORDS} per call")


def _check_not_empty(values: dict[str, Any]) -> None:
    if not values:
        raise OdooRefused("No values provided for record update")


def _check_choice(name: str, value: str, allowed: tuple[str, ...]) -> None:
    if value not in allowed:
        raise OdooRefused(f"{name} must be {' or '.join(map(repr, allowed))}, got {value!r}")


def _not_found(model: str, record_id: int) -> OdooRefused:
    return OdooRefused(f"Record not found: {model} with ID {record_id}")


async def _missing(
    backend: Backend, model: str, ids: list[int], in_context: dict[str, Any]
) -> list[int]:
    """Which of the records are not there for this login; archived ones are."""
    await backend.check_access(model, "read")
    context = {**in_context.get("context", {}), "active_test": False}
    found = await backend.call(
        model, "search", [[["id", "in", ids]]], {"context": context}, write=False
    )
    if not isinstance(found, list):
        raise unexpected_answer()
    return [record_id for record_id in ids if record_id not in found]


async def _check_record_exists(
    backend: Backend, model: str, record_id: int, in_context: dict[str, Any]
) -> None:
    if await _missing(backend, model, [record_id], in_context):
        raise _not_found(model, record_id)


async def _check_records_exist(
    backend: Backend, model: str, ids: list[int], in_context: dict[str, Any]
) -> None:
    if missing := await _missing(backend, model, ids, in_context):
        raise OdooRefused(f"Record(s) not found: {model} with ID(s) {missing}")


async def _check_attachments(backend: Backend, ids: list[int]) -> None:
    """A message shows its attachments to everyone who can read it, so the
    record a file belongs to has to be open as well."""
    await backend.check_access("ir.attachment", "read")
    query = [ids, ["res_model"]]
    rows = rows_by_id(await backend.call("ir.attachment", "read", query, {}, write=False))
    if missing := [i for i in ids if i not in rows]:
        raise OdooRefused(f"Record(s) not found: ir.attachment with ID(s) {missing}")
    for attachment_id in ids:
        owner = rows[attachment_id].get("res_model")
        if owner:
            await backend.check_access(str(owner), "read")


def _as_html(text: str) -> str:
    """Plain text as HTML that shows exactly this text, line breaks included."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return f"<p>{'<br>'.join(html.escape(line, quote=False) for line in lines)}</p>"


# ---- after the change --------------------------------------------------------


def _changed_ids(answer: Any, count: int) -> list[int]:
    """The ids of what was made. Odoo gives one id bare or in a list."""
    ids = answer if isinstance(answer, list) else [answer]
    if len(ids) != count or not all(map(is_record_id, ids)):
        raise WriteOutcomeUnknown()
    return ids


async def _named(
    backend: Backend, model: str, ids: list[int], in_context: dict[str, Any]
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """The records with their names, and a `note` when some have none. Only
    after a confirmed change, so this never raises for Odoo's sake."""
    rows: Rows = {}
    try:
        async with asyncio.timeout(NAMES_SECONDS):
            await backend.check_access(model, "read")
            query = [ids, ["display_name"]]
            rows = rows_by_id(await backend.call(model, "read", query, in_context, write=False))
    except (OdooError, TimeoutError):
        pass
    records = [
        {"id": i, "display_name": rows[i].get("display_name")} if i in rows else {"id": i}
        for i in ids
    ]
    if all(i in rows for i in ids):
        return records, {}
    return records, {
        "note": "The change was carried out. Only the names of the records could not be read "
        "afterwards, so do not repeat it."
    }


async def _updated(
    backend: Backend, model: str, ids: list[int], in_context: dict[str, Any]
) -> dict[str, Any]:
    records, note = await _named(backend, model, ids, in_context) if ids else ([], {})
    return {
        "success": True,
        "updated_count": len(ids),
        "records": records,
        "message": f"Successfully updated {len(ids)} {model} record(s)",
        **note,
    }


__all__ = [
    "create_record",
    "create_records",
    "delete_record",
    "post_message",
    "update_record",
    "update_records",
]
