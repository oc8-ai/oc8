"""The tiers the runtimes can tier a connection tool's call at
(`guardrails.catalog.tool_tiers`), which a learned raise of a kindless rule
relies on: as `classify_tier` tiers it, or nothing when that is unknown."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

import pytest

from oc8 import models as m
from oc8.guardrails.catalog import admin_frame_of, tool_tiers
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

SCOPES = {"read": ["mail_read"], "modify": ["mail_draft", "mail_send", "mail_delete"]}


@dataclass
class _Listed:
    name: str
    parameters: dict[str, Any] = field(default_factory=dict)
    annotations: dict[str, Any] | None = None


async def _tiers(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    *,
    config: dict[str, Any] | None = None,
    listing: list[_Listed] | None = None,
) -> frozenset[str]:
    tenant = uuid.uuid4()
    monkeypatch.setattr("oc8.agent.mcp_pool.warm_tools", lambda _id: listing)
    async with app_session(tenant) as db:
        db.add(
            m.McpConnection(
                tenant_id=tenant,
                name="email",
                server_url="",
                transport="stdio",
                config=config or {},
                scopes=SCOPES,
            )
        )
        await db.flush()
        return await tool_tiers(db, tenant_id=tenant, connection="email", tool=tool)


_ALL = [_Listed("mail_read"), _Listed("mail_draft"), _Listed("mail_send"), _Listed("mail_delete")]
_SKIP = {"mail_send": {"subtype": ["note"]}}


async def test_an_unknown_tool_has_no_tiers(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert await _tiers(app_session, monkeypatch, "mail_archive", listing=_ALL) == frozenset()


async def test_an_unknown_connection_has_no_tiers(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        assert await tool_tiers(db, tenant_id=tenant, connection="x", tool="y") == frozenset()


async def test_a_cold_listing_has_no_tiers(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Its annotations (a destructive hint) are unknown, so is its tier.
    assert await _tiers(app_session, monkeypatch, "mail_draft", listing=None) == frozenset()


async def test_a_write_tool_with_known_annotations_is_write(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert await _tiers(app_session, monkeypatch, "mail_draft", listing=_ALL) == {"write"}


async def test_a_destructive_hint_is_read_off_the_listing(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    listing = [_Listed("mail_draft", annotations={"destructiveHint": True})]
    assert await _tiers(app_session, monkeypatch, "mail_draft", listing=listing) == {"destructive"}


async def test_an_outward_tool_is_outward(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = {"outward_tools": ["mail_send"]}
    assert await _tiers(app_session, monkeypatch, "mail_send", config=config, listing=_ALL) == {
        "outward"
    }


async def test_a_write_tool_with_a_skip_spec_is_write_and_outward(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = {"outward_tools": ["mail_send"], "outward_skip_spec": _SKIP}
    assert await _tiers(app_session, monkeypatch, "mail_send", config=config, listing=_ALL) == {
        "write",
        "outward",
    }


async def test_a_destructive_tool_with_a_skip_spec_is_destructive_and_outward(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = {
        "outward_tools": ["mail_send"],
        "destructive_tools": ["mail_send"],
        "outward_skip_spec": _SKIP,
    }
    assert await _tiers(app_session, monkeypatch, "mail_send", config=config, listing=_ALL) == {
        "destructive",
        "outward",
    }


@pytest.mark.parametrize(
    "skip", [{"mail_send": ["note"]}, {"mail_send": None}, ["mail_send"], "mail_send"]
)
async def test_a_malformed_skip_spec_never_skips(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, skip: Any
) -> None:
    # As `agent.outward.is_outward_skipped`: only a mapping per tool skips.
    config = {"outward_tools": ["mail_send"], "outward_skip_spec": skip}
    assert await _tiers(app_session, monkeypatch, "mail_send", config=config, listing=_ALL) == {
        "outward"
    }


def test_any_closed_department_frame_is_the_admins() -> None:
    closed = {"tools": {"email": {"enabled": True}}, "closed": True}
    # A standard department's closed frame too, not only a personal one's.
    dept = m.Department(name="Vertrieb", frame=closed)
    assert admin_frame_of(dept) == closed
    assert admin_frame_of(m.Department(name="Offen", frame={})) is None
    assert admin_frame_of(None) is None
