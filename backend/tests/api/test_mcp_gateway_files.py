"""A file a CLI runtime's call names through the tool gateway is pinned to its
id before the call is decided, exactly as `/tools` and the in-process engine
pin it: the approval, its card and the call that runs after it name one
file, and a reference that resolves to no file of the run is refused before
anything is held."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.agent.run_files import current_run_files, resolve_file_arguments
from oc8.storage.attachments import store_attachment_bytes
from tests.api.test_mcp_gateway import _FakeMcp, _rpc, _seed, _token
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
DECK = b"PK\x03\x04 deck the approver saw \x00\x01" * 40
NEWER = b"PK\x03\x04 a newer deck, same name \x00\x02" * 40
#: Over the connection's 3000 threshold: the call is held for a person.
HELD = {"itemId": "01ABC", "amount_total": 3900}


class _FileMcp(_FakeMcp):
    """A server whose `replace_file` takes a run file at `file`, and which
    resolves it the way a real session does before the call leaves."""

    sent: list[dict[str, Any]] = []

    async def __aenter__(self) -> _FileMcp:
        from oc8.modelrouter import NeutralTool

        self.tools = [
            NeutralTool(
                name="replace_file",
                description="Replace a file.",
                parameters={"type": "object"},
                file_arguments=(("file",),),
            )
        ]
        return self

    async def call(self, name: str, arguments: dict[str, Any]) -> str:
        type(self).sent.append(
            await resolve_file_arguments(arguments, [("file",)], current_run_files())
        )
        return '{"id": "item-1"}'


async def _world(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """A run whose connection offers `replace_file`, listed once, as a
    harness lists its tools before it calls one."""
    _FileMcp.sent = []
    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _FileMcp)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent_id, run_id, _task = await _seed(
            db, tenant, config_extra={"value_spec": {"direct_fields": ["amount_total"]}}
        )
        conn = (
            await db.execute(select(m.McpConnection).where(m.McpConnection.tenant_id == tenant))
        ).scalar_one()
        conn.scopes = {"read": [], "write": ["replace_file"]}
    code, body = await _rpc(_token(tenant, agent_id, run_id), "tools/list")
    assert code == 200, body
    assert "replace_file" in {t["name"] for t in body["result"]["tools"]}
    return tenant, agent_id, run_id


async def _file(
    app_session: AppSessionFactory,
    tenant: uuid.UUID,
    owner: uuid.UUID,
    raw: bytes,
    name: str = "deck.pptx",
) -> str:
    async with app_session(tenant) as db:
        row = await store_attachment_bytes(
            db,
            tenant_id=tenant,
            owner_type="agent_run",
            owner_id=owner,
            filename=name,
            raw=raw,
            content_type=PPTX,
        )
    return str(row.id)


async def _call(
    tenant: uuid.UUID, agent_id: uuid.UUID, run_id: uuid.UUID, arguments: dict[str, Any]
) -> dict[str, Any]:
    code, body = await _rpc(
        _token(tenant, agent_id, run_id),
        "tools/call",
        {"name": "replace_file", "arguments": arguments},
    )
    assert code == 200, body
    return dict(body["result"])


async def _approvals(app_session: AppSessionFactory, tenant: uuid.UUID) -> list[Any]:
    async with app_session(tenant) as db:
        return list(
            (
                await db.execute(
                    select(m.ApprovalRequest).where(m.ApprovalRequest.tenant_id == tenant)
                )
            )
            .scalars()
            .all()
        )


async def test_a_name_is_held_as_its_id_with_the_file_on_the_card(
    app_session: AppSessionFactory, minio_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, agent_id, run_id = await _world(app_session, monkeypatch)
    deck = await _file(app_session, tenant, run_id, DECK)

    result = await _call(tenant, agent_id, run_id, {**HELD, "file": "deck.pptx"})

    assert result["isError"] is True
    assert "approval" in result["content"][0]["text"].lower()
    (approval,) = await _approvals(app_session, tenant)
    assert approval.payload["arguments"] == {**HELD, "file": deck}
    assert approval.payload["files"] == [
        {
            "file_id": deck,
            "name": "deck.pptx",
            "size": len(DECK),
            "mime_type": PPTX,
            "resolved": True,
            # No office feature in tests: the card says so at once.
            "previews": [],
            "preview_note": approval.payload["files"][0]["preview_note"],
        }
    ]
    assert approval.payload["file_target"] == "itemId: 01ABC · amount_total: 3900"
    assert _FileMcp.sent == []


async def test_a_file_of_the_same_name_written_after_the_hold_is_not_what_goes_out(
    app_session: AppSessionFactory, minio_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.agent.engine import _call_sig
    from oc8.modelrouter import ToolCall

    tenant, agent_id, run_id = await _world(app_session, monkeypatch)
    deck = await _file(app_session, tenant, run_id, DECK)
    await _call(tenant, agent_id, run_id, {**HELD, "file": "deck.pptx"})
    (approval,) = await _approvals(app_session, tenant)
    pinned = approval.payload["arguments"]

    # A newer file of the same name, then the person approves the call as held.
    newer = await _file(app_session, tenant, run_id, NEWER)
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        run.context = {
            **run.context,
            "resolved_tool_approvals": [
                {
                    "sig": _call_sig(ToolCall(id="x", name="replace_file", arguments=pinned)),
                    "tool": "replace_file",
                    "arguments": pinned,
                    "decision": "approve",
                }
            ],
        }

    result = await _call(tenant, agent_id, run_id, pinned)

    assert result.get("isError") is not True, result
    (sent,) = _FileMcp.sent
    assert sent["file"]["file_id"] == deck != newer
    import base64

    assert base64.b64decode(sent["file"]["content_base64"]) == DECK
    # The bare name now names two files: refused, never guessed.
    again = await _call(tenant, agent_id, run_id, {**HELD, "file": "deck.pptx"})
    assert again["isError"] is True
    assert "Several files are named" in again["content"][0]["text"]
    assert len(_FileMcp.sent) == 1


@pytest.mark.parametrize("reference", ["workspace path", "another run", "another tenant"])
async def test_a_reference_that_resolves_to_no_file_of_the_run_is_refused_unheld(
    app_session: AppSessionFactory,
    minio_url: str,
    monkeypatch: pytest.MonkeyPatch,
    reference: str,
) -> None:
    tenant, agent_id, run_id = await _world(app_session, monkeypatch)
    if reference == "workspace path":
        ref = "/workspace/output/deck.pptx"
    elif reference == "another run":
        ref = await _file(app_session, tenant, uuid.uuid4(), DECK)
    else:
        ref = await _file(app_session, uuid.uuid4(), run_id, DECK)

    result = await _call(tenant, agent_id, run_id, {**HELD, "file": ref})

    assert result["isError"] is True
    text = result["content"][0]["text"]
    assert "If this file was already approved, pass the file id from the approval." in text
    assert "approval" not in text.split("If this file")[0].lower()
    assert await _approvals(app_session, tenant) == []
    assert _FileMcp.sent == []


# --- a run whose tool list predates file references ----------------------------


async def _forget_file_arguments(
    app_session: AppSessionFactory, tenant: uuid.UUID, run_id: uuid.UUID
) -> None:
    """The run's cached tool list as a run listed before file references
    existed left it: its routes, without where each tool takes a file."""
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        assert "tool_routes" in run.context
        run.context = {
            k: v
            for k, v in run.context.items()
            if k not in ("tool_file_arguments", "tool_file_connections")
        }


async def test_a_run_listed_before_file_references_still_pins_a_name(
    app_session: AppSessionFactory, minio_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, agent_id, run_id = await _world(app_session, monkeypatch)
    await _forget_file_arguments(app_session, tenant, run_id)
    deck = await _file(app_session, tenant, run_id, DECK)

    result = await _call(tenant, agent_id, run_id, {**HELD, "file": "deck.pptx"})

    assert result["isError"] is True
    (approval,) = await _approvals(app_session, tenant)
    assert approval.payload["arguments"] == {**HELD, "file": deck}
    assert _FileMcp.sent == []


async def test_a_run_listed_before_file_references_refuses_a_file_out_of_its_reach(
    app_session: AppSessionFactory, minio_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, agent_id, run_id = await _world(app_session, monkeypatch)
    await _forget_file_arguments(app_session, tenant, run_id)
    elsewhere = await _file(app_session, tenant, uuid.uuid4(), DECK)

    result = await _call(tenant, agent_id, run_id, {**HELD, "file": elsewhere})

    assert result["isError"] is True
    assert "If this file was already approved" in result["content"][0]["text"]
    assert await _approvals(app_session, tenant) == []
    assert _FileMcp.sent == []


async def test_a_call_whose_file_arguments_cannot_be_told_is_refused(
    app_session: AppSessionFactory, minio_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, agent_id, run_id = await _world(app_session, monkeypatch)
    await _forget_file_arguments(app_session, tenant, run_id)
    await _file(app_session, tenant, run_id, DECK)

    async def _lists_nothing(*_a: Any, **_kw: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr("oc8.api.mcp_gateway._list_tools", _lists_nothing)

    result = await _call(tenant, agent_id, run_id, {**HELD, "file": "deck.pptx"})

    assert result["isError"] is True
    assert "which of its arguments take a file" in result["content"][0]["text"]
    assert await _approvals(app_session, tenant) == []
    assert _FileMcp.sent == []


async def test_an_approval_of_a_bare_name_does_not_run_whatever_carries_it_now(
    app_session: AppSessionFactory, minio_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A call approved while its file was named by its name only (held before
    file references were pinned) is not honoured for the file that carries
    that name now: an approval stands for a file id, and the call is asked
    again for the file it would really send."""
    from oc8.agent.engine import _call_sig
    from oc8.modelrouter import ToolCall

    tenant, agent_id, run_id = await _world(app_session, monkeypatch)
    await _forget_file_arguments(app_session, tenant, run_id)
    by_name = {**HELD, "file": "deck.pptx"}
    newer = await _file(app_session, tenant, run_id, NEWER)
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        run.context = {
            **run.context,
            "resolved_tool_approvals": [
                {
                    "sig": _call_sig(ToolCall(id="x", name="replace_file", arguments=by_name)),
                    "tool": "replace_file",
                    "arguments": by_name,
                    "decision": "approve",
                }
            ],
        }

    result = await _call(tenant, agent_id, run_id, by_name)

    assert result["isError"] is True
    assert _FileMcp.sent == []
    (approval,) = await _approvals(app_session, tenant)
    assert approval.payload["arguments"] == {**HELD, "file": newer}


async def _listed_while_down(
    app_session: AppSessionFactory, tenant: uuid.UUID, run_id: uuid.UUID
) -> None:
    """The run's record as a listing left it while this run's system was down:
    it covers another system only, so it says nothing of `replace_file`."""
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        run.context = {
            **run.context,
            "tool_file_arguments": {},
            "tool_file_connections": ["another-system"],
        }


async def test_a_tool_of_a_system_down_while_listing_is_not_taken_to_take_no_file(
    app_session: AppSessionFactory, minio_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, agent_id, run_id = await _world(app_session, monkeypatch)
    await _listed_while_down(app_session, tenant, run_id)
    deck = await _file(app_session, tenant, run_id, DECK)

    result = await _call(tenant, agent_id, run_id, {**HELD, "file": "deck.pptx"})

    assert result["isError"] is True
    (approval,) = await _approvals(app_session, tenant)
    assert approval.payload["arguments"] == {**HELD, "file": deck}
    assert _FileMcp.sent == []


async def test_a_tool_of_a_system_still_down_is_refused(
    app_session: AppSessionFactory, minio_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, agent_id, run_id = await _world(app_session, monkeypatch)
    await _listed_while_down(app_session, tenant, run_id)
    elsewhere = await _file(app_session, tenant, uuid.uuid4(), DECK)

    async def _still_down(*_a: Any, **_kw: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr("oc8.api.mcp_gateway._list_tools", _still_down)

    result = await _call(tenant, agent_id, run_id, {**HELD, "file": elsewhere})

    assert result["isError"] is True
    assert "which of its arguments take a file" in result["content"][0]["text"]
    assert await _approvals(app_session, tenant) == []
    assert _FileMcp.sent == []
