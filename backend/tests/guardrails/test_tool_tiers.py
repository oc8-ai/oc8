"""The tiers the runtimes can tier a connection tool's call at
(`guardrails.catalog.tool_tiers`), which a learned raise of a kindless rule
relies on: as `classify_tier` tiers it, or nothing when that is unknown."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

import pytest

from oc8 import models as m
from oc8.guardrails.catalog import (
    ToolHarm,
    deletes_or_irreversible,
    refuses_suggestion,
    tiers_refuse_suggestion,
    tool_harm,
    tool_tiers,
)
from oc8.learning.rule_patterns import Pattern
from tests.conftest import AppSessionFactory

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


async def _deletes(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    *,
    config: dict[str, Any],
    listing: list[_Listed] | None,
) -> bool:
    tenant = uuid.uuid4()
    monkeypatch.setattr("oc8.agent.mcp_pool.warm_tools", lambda _id: listing)
    async with app_session(tenant) as db:
        db.add(
            m.McpConnection(
                tenant_id=tenant,
                name="email",
                server_url="",
                transport="stdio",
                config=config,
                scopes=SCOPES,
            )
        )
        await db.flush()
        return await deletes_or_irreversible(db, tenant_id=tenant, connection="email", tool=tool)


@pytest.mark.parametrize("key", ["destructive_tools", "irreversible_tools"])
@pytest.mark.parametrize("warm", [True, False])
async def test_an_outward_tool_the_config_says_deletes_is_found_warm_or_cold(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, key: str, warm: bool
) -> None:
    # The outward rank would hide it: `tool_tiers` says {"outward"}.
    config = {"outward_tools": ["mail_send"], key: ["mail_send"]}
    listing = _ALL if warm else None
    assert await _deletes(app_session, monkeypatch, "mail_send", config=config, listing=listing)


async def test_a_destructive_hint_is_found_on_an_outward_tool(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    listing = [_Listed("mail_send", annotations={"destructiveHint": True})]
    config = {"outward_tools": ["mail_send"]}
    assert await _deletes(app_session, monkeypatch, "mail_send", config=config, listing=listing)


async def test_a_plain_outward_tool_does_not_delete(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = {"outward_tools": ["mail_send"], "destructive_tools": ["mail_delete"]}
    for listing in (_ALL, None):
        assert not await _deletes(
            app_session, monkeypatch, "mail_send", config=config, listing=listing
        )


@pytest.mark.parametrize("hint", [1, "true"], ids=["int", "str"])
async def test_a_truthy_destructive_hint_counts_as_classify_tier_reads_it(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, hint: Any
) -> None:
    listing = [_Listed("mail_send", annotations={"destructiveHint": hint})]
    config = {"outward_tools": ["mail_send"]}
    assert await _deletes(app_session, monkeypatch, "mail_send", config=config, listing=listing)
    # And `classify_tier` raises the same hint on a write tool to destructive.
    tiers = await _tiers(
        app_session,
        monkeypatch,
        "mail_draft",
        listing=[_Listed("mail_draft", annotations={"destructiveHint": hint})],
    )
    assert "destructive" in tiers


async def test_an_outward_key_with_unknown_tiers_refuses_a_suggestion() -> None:
    assert tiers_refuse_suggestion(frozenset(), tier="outward")
    # A write key still learns, kind-scoped (nothing is raised in place).
    assert not tiers_refuse_suggestion(frozenset(), tier="write")
    assert not tiers_refuse_suggestion(frozenset({"outward"}), tier="outward")
    assert tiers_refuse_suggestion(frozenset({"outward", "destructive"}), tier="outward")


# -- the harm class (decision 4) -----------------------------------------------


@pytest.mark.parametrize(
    ("config", "hint", "harm"),
    [
        ({}, False, "none"),
        ({"outward_tools": ["t"]}, False, "none"),
        ({"outward_tools": ["t"], "irreversible_tools": ["t"]}, False, "irreversible_send"),
        ({"irreversible_tools": ["t"]}, False, "irreversible"),
        ({"destructive_tools": ["t"]}, False, "deletes"),
        (
            {"outward_tools": ["t"], "irreversible_tools": ["t"], "destructive_tools": ["t"]},
            False,
            "deletes",
        ),
        ({"outward_tools": ["t"], "irreversible_tools": ["t"]}, True, "deletes"),
        ({"irreversible_tools": ["t"]}, True, "deletes"),
        # Another tool's entry says nothing about this one.
        (
            {"outward_tools": ["t"], "irreversible_tools": ["u"], "destructive_tools": ["u"]},
            False,
            "none",
        ),
        # A present but malformed list names every tool (fail closed) ...
        ({"outward_tools": ["t"], "destructive_tools": "t"}, False, "deletes"),
        ({"outward_tools": ["t"], "destructive_tools": {"t": 1}}, False, "deletes"),
        ({"outward_tools": ["t"], "irreversible_tools": "t"}, False, "irreversible"),
        ({"irreversible_tools": 1}, False, "irreversible"),
        # ... while a malformed outward list never makes a send of it.
        ({"outward_tools": "t", "irreversible_tools": ["t"]}, False, "irreversible"),
        # An empty value is no value.
        ({"destructive_tools": None, "irreversible_tools": []}, False, "none"),
    ],
)
async def test_tool_harm(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    config: dict[str, Any],
    hint: bool,
    harm: ToolHarm,
) -> None:
    tenant = uuid.uuid4()
    listing = [_Listed("t", annotations={"destructiveHint": True} if hint else None)]
    monkeypatch.setattr("oc8.agent.mcp_pool.warm_tools", lambda _id: listing)
    async with app_session(tenant) as db:
        db.add(
            m.McpConnection(
                tenant_id=tenant,
                name="email",
                server_url="",
                transport="stdio",
                config=config,
                scopes={"modify": ["t"]},
            )
        )
        await db.flush()
        assert await tool_harm(db, tenant_id=tenant, connection="email", tool="t") == harm
        # The split never changes the yes/no answer that existed before.
        assert await deletes_or_irreversible(
            db, tenant_id=tenant, connection="email", tool="t"
        ) == (harm != "none")


async def test_an_unknown_connection_has_no_harm(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        assert await tool_harm(db, tenant_id=tenant, connection="x", tool="y") == "none"


async def test_the_config_alone_classes_a_tool_with_a_cold_listing(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    monkeypatch.setattr("oc8.agent.mcp_pool.warm_tools", lambda _id: None)
    async with app_session(tenant) as db:
        db.add(
            m.McpConnection(
                tenant_id=tenant,
                name="email",
                server_url="",
                transport="stdio",
                config={"outward_tools": ["t"], "irreversible_tools": ["t"]},
                scopes={"modify": ["t"]},
            )
        )
        await db.flush()
        harm = await tool_harm(db, tenant_id=tenant, connection="email", tool="t")
    assert harm == "irreversible_send"


@pytest.mark.parametrize("pattern", ["always", "up_to"])
def test_always_and_up_to_keep_refusing_every_irreversible_tool(pattern: Pattern) -> None:
    assert refuses_suggestion(
        frozenset({"outward"}), "irreversible_send", tier="outward", pattern=pattern
    )


@pytest.mark.parametrize("pattern", ["always", "up_to"])
@pytest.mark.parametrize(
    ("tiers", "harm", "tier"),
    [
        (frozenset({"outward"}), "none", "outward"),
        (frozenset(), "none", "outward"),
        (frozenset(), "none", "write"),
        (frozenset({"outward", "destructive"}), "none", "outward"),
        (frozenset({"write"}), "irreversible", "write"),
        (frozenset({"outward"}), "deletes", "outward"),
    ],
)
def test_always_and_up_to_keep_todays_gate(
    pattern: Pattern, tiers: frozenset[str], harm: ToolHarm, tier: str
) -> None:
    today = tiers_refuse_suggestion(tiers, tier=tier) or harm != "none"
    assert refuses_suggestion(tiers, harm, tier=tier, pattern=pattern) == today


def test_domains_are_allowed_on_an_irreversible_send_tool() -> None:
    assert not refuses_suggestion(
        frozenset({"outward", "irreversible"}),
        "irreversible_send",
        tier="outward",
        pattern="domains",
    )
    assert not refuses_suggestion(
        frozenset({"outward"}), "irreversible_send", tier="outward", pattern="domains"
    )
    assert not refuses_suggestion(frozenset({"outward"}), "none", tier="outward", pattern="domains")


@pytest.mark.parametrize("harm", ["deletes", "irreversible"])
def test_domains_are_never_allowed_on_a_deleting_or_non_sending_irreversible_tool(
    harm: ToolHarm,
) -> None:
    assert refuses_suggestion(frozenset({"outward"}), harm, tier="outward", pattern="domains")


def test_domains_are_refused_where_the_tiers_say_it_deletes_or_cannot_be_undone() -> None:
    # Pre-flight F3: the tiers keep the gate closed should `tool_harm` ever
    # disagree with them.
    assert refuses_suggestion(
        frozenset({"outward", "destructive"}), "none", tier="outward", pattern="domains"
    )
    assert refuses_suggestion(
        frozenset({"outward", "irreversible"}), "none", tier="outward", pattern="domains"
    )


def test_domains_on_an_outward_tool_still_need_a_warm_listing() -> None:
    assert refuses_suggestion(frozenset(), "none", tier="outward", pattern="domains")
    assert refuses_suggestion(frozenset(), "irreversible_send", tier="outward", pattern="domains")


@pytest.mark.parametrize("tier", ["write", "outward"])
def test_domains_on_an_irreversible_send_tool_need_a_warm_listing_at_any_tier(tier: str) -> None:
    assert refuses_suggestion(frozenset(), "irreversible_send", tier=tier, pattern="domains")
    assert not refuses_suggestion(frozenset(), "none", tier="write", pattern="domains")
