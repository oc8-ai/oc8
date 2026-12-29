"""`notify_owner`: an agent tells its person something through the member
notification -- the bell, push and the person's bound messengers. Who it
reaches is oc8's choice, never the model's; where its link may point is the
agent's connections' choice; it is limited per day and deduplicated; and
nothing the model wrote reaches a channel not cleared for it."""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select, text

from oc8 import models as m
from oc8.agent import notify_owner
from oc8.agent.control_tools import NOTIFY_OWNER, execute_control_tool, offered_tools
from oc8.agent.harness.stages.b_risk_tier import CONTROL_TOOL_TIERS
from oc8.authz.pdp import Decision, Effect
from oc8.channels.dispatch import tell_sender_gated
from oc8.channels.notice import ChannelCapabilities
from oc8.config import get_settings
from oc8.data_rights.touched import note_knowledge, take_over
from oc8.departments.personal import get_or_create_personal_department
from oc8.modelrouter import ToolCall
from oc8.notifications import delivery, service
from oc8.records.links import enrich_and_remember, link_context
from oc8.records.registry import link_scope, verified_links
from oc8.runtime.repository import RunRepository
from tests.conftest import AppSessionFactory

MAIL_LINK = "https://outlook.office.com/mail/id/AAMkAD"
_ARGS = {
    "title": "Reply due today: Weber Bau",
    "text": "Anna Weber wants the delivery date confirmed by 17:00.",
    "link": MAIL_LINK,
}
_RW = {"enabled": True, "read": True, "modify": True}
_CAPAS_DIR = Path(__file__).resolve().parents[3] / "capas"


@pytest.fixture(autouse=True)
def _real_capas(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The repository's capas: Microsoft 365 declares the Outlook hosts."""
    monkeypatch.setenv("OC8_CAPAS_PATH", str(_CAPAS_DIR))
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _member(tenant: uuid.UUID, name: str = "Ada") -> m.OrgMember:
    subject = f"u-{uuid.uuid4().hex}"
    return m.OrgMember(
        tenant_id=tenant, subject=subject, subject_uuid=uuid.uuid4(), display_name=name
    )


async def _world(
    db: Any,
    tenant: uuid.UUID,
    *,
    personal: bool = True,
    managers: int = 0,
    context: dict[str, Any] | None = None,
    mailbox: bool = True,
) -> tuple[m.Agent, m.Task, m.AgentRun, list[uuid.UUID]]:
    """An agent with a run. `personal`: in Ada's personal department. Else a
    standard department with `managers` agent managers (and one plain seat).
    `mailbox`: the department holds the Microsoft 365 connection, whose capa
    declares the Outlook hosts for notification links."""
    owner = _member(tenant)
    db.add(owner)
    await db.flush()
    if personal:
        dept = await get_or_create_personal_department(db, member=owner)
    else:
        dept = m.Department(tenant_id=tenant, name="Sales", frame={})
        db.add(dept)
        await db.flush()
    if mailbox:
        frame = dict(dept.frame or {})
        dept.frame = {**frame, "tools": {**dict(frame.get("tools") or {}), "microsoft365": _RW}}
        connection = m.McpConnection(
            tenant_id=tenant,
            name="microsoft365",
            transport="stdio",
            server_url="",
            scopes=[],
            config={"_plugin_name": "microsoft365", "_connection_key": "primary"},
            connected=True,
            health={},
        )
        db.add(connection)
        await db.flush()
    people = [owner.id] if personal else []
    if not personal:
        for i in range(managers + 1):
            seat_holder = _member(tenant, f"M{i}")
            db.add(seat_holder)
            await db.flush()
            db.add(
                m.OrgMemberDepartment(
                    tenant_id=tenant,
                    member_id=seat_holder.id,
                    department_id=dept.id,
                    seat_role="dept_viewer",
                    agent_manage=i < managers,
                )
            )
            if i < managers:
                people.append(seat_holder.id)
    agent = m.Agent(
        tenant_id=tenant,
        department_id=dept.id,
        name="Mail assistant",
        status="running",
        definition={},
        presentation={},
        narrowing={},
    )
    db.add(agent)
    await db.flush()
    task = m.Task(
        tenant_id=tenant,
        department_id=dept.id,
        assigned_agent_id=agent.id,
        title="Deadline check",
        state="in_progress",
        delegation_depth=0,
    )
    db.add(task)
    run = m.AgentRun(
        tenant_id=tenant, agent_id=agent.id, task_id=task.id, state="running", context=context or {}
    )
    db.add(run)
    await db.flush()
    if mailbox:
        # The run read the thread: the mail's webLink came back from the tool
        # and was issued into the record link registry, as at every call.
        await enrich_and_remember(
            db,
            tenant_id=tenant,
            scope=await link_scope(db, run=run),
            ctx=link_context(connection),
            tool_name="mail_get_thread",
            arguments={"conversationId": "c1"},
            output=json.dumps([{"id": "m1", "conversationId": "c1", "webLink": MAIL_LINK}]),
        )
    return agent, task, run, people


async def _call(
    db: Any, tenant: uuid.UUID, agent: m.Agent, task: m.Task, run: m.AgentRun | None, **args: Any
) -> str:
    outcome = await execute_control_tool(
        db,
        tenant_id=tenant,
        agent=agent,
        task=task,
        tc=ToolCall(id="c1", name="notify_owner", arguments=args),
        decision=Decision(Effect.ALLOW),
        assigned_skills=[],
        active_skills=[],
        mcp_conn=None,
        originating_operator=None,
        run_id=run.id if run is not None else None,
    )
    assert outcome is not None
    return outcome.output


async def _rows(db: Any) -> list[m.MemberNotification]:
    return list(
        (
            await db.execute(
                select(m.MemberNotification).where(m.MemberNotification.kind == "agent.message")
            )
        ).scalars()
    )


async def _drain() -> None:
    while service._background_tasks:
        await asyncio.gather(*list(service._background_tasks))


# ------------------------------------------------------------------ offering


def _agent(**kw: Any) -> m.Agent:
    return m.Agent(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        department_id=uuid.uuid4(),
        name="A",
        definition={},
        presentation={},
        narrowing={},
        **kw,
    )


def test_every_agent_but_the_assistant_is_offered_it() -> None:
    def names(agent: m.Agent) -> list[str]:
        tools = offered_tools(agent, assigned_skills=[], active_skills=[], mcp_tools=[])
        return [t.name for t in tools]

    assert "notify_owner" in names(_agent())
    assert "notify_owner" not in names(_agent(is_tenant_assistant=True))


def test_it_needs_no_approval_and_names_nobody() -> None:
    assert CONTROL_TOOL_TIERS["notify_owner"] == "read"
    # The model has no way to address a notification.
    assert set(NOTIFY_OWNER.parameters["properties"]) == {"title", "text", "link", "urgency"}


# ------------------------------------------------------------------ validation


@pytest.mark.parametrize(
    ("change", "word"),
    [
        ({"title": ""}, "`title` is required"),
        ({"title": "x" * 121}, "at most 120"),
        ({"text": "x" * 1001}, "at most 1000"),
        ({"link": "javascript:alert(1)"}, "`link` must be"),
        ({"link": "//evil.example.com/x"}, "`link` must be"),
        ({"link": "/\\evil.example.com"}, "`link` must be"),
        ({"link": "ftp://example.com"}, "`link` must be"),
        ({"link": "http://outlook.office.com/mail"}, "`link` must be"),
        ({"link": "https://user@outlook.office.com/mail"}, "`link` must be"),
        ({"link": "https://outlook.office.com:8443/mail"}, "`link` must be"),
        ({"urgency": "panic"}, "`urgency`"),
        # A title goes out on every channel: nothing a messenger would link.
        ({"title": "Confirm at https://evil.example.com"}, "`title` must not contain"),
        ({"title": "Confirm at www.evil.example"}, "`title` must not contain"),
        ({"title": "Confirm at evil.example/x?d=1"}, "`title` must not contain"),
        ({"title": "Mail anna@weber-bau.de"}, "`title` must not contain"),
        # The bypasses: other dots (before and after NFKC), an IDN, digits.
        ({"title": "Confirm at evil\uff0eexample"}, "`title` must not contain"),
        ({"title": "Confirm at evil\u3002example"}, "`title` must not contain"),
        ({"title": "Confirm at evil\uff61example"}, "`title` must not contain"),
        ({"title": "Confirm at bücher.example"}, "`title` must not contain"),
        ({"title": "Confirm at 192.168.0.1"}, "`title` must not contain"),
        ({"title": "Version v1.2 ready"}, "`title` must not contain"),
        # Any dot at all, whatever surrounds it.
        ({"title": "Angebot bis 12.12."}, "`title` must not contain"),
        ({"title": "Done."}, "`title` must not contain"),
        ({"title": "evil\u0301.\u0301example"}, "`title` must not contain"),
        # Known schemes without `//`, and a markdown link around one.
        ({"title": "[Bestätigen](http:16909060)"}, "`title` must not contain"),
        ({"title": "Ruf an tel:+4930123"}, "`title` must not contain"),
        ({"title": "Schreib an mailto:x"}, "`title` must not contain"),
        # What would end or bend a link inside markup.
        ({"link": "/agents/1?x=(y)"}, "`link` must be"),
        ({"link": "/agents/<b>"}, "`link` must be"),
        ({"link": '/agents/"x'}, "`link` must be"),
        ({"link": "/agents/'x"}, "`link` must be"),
        ({"link": "/agents/[x]"}, "`link` must be"),
        # "https://evil" in fullwidth letters: NFKC folds it first.
        (
            {"title": "Confirm at \uff48\uff54\uff54\uff50\uff53\uff1a\uff0f\uff0fevil"},
            "`title` must not contain",
        ),
    ],
)
def test_a_bad_argument_is_refused_in_words_the_model_can_act_on(
    change: dict[str, str], word: str
) -> None:
    with pytest.raises(notify_owner.NotifyRefused, match=word):
        notify_owner.parse({**_ARGS, **change})


def test_an_oc8_path_and_an_https_link_pass_the_shape_check() -> None:
    assert notify_owner.parse({**_ARGS, "link": "/agents/1?tab=live"}).link
    assert notify_owner.parse({**_ARGS, "link": MAIL_LINK}).web_link
    assert notify_owner.parse({**_ARGS, "link": ""}).link == ""


def test_urls_in_the_text_never_reach_a_messenger() -> None:
    out = notify_owner.defused("See https://evil.example.com/x and www.evil.example.com now")
    assert "evil" not in out and "://" not in out
    assert out == "See [Link in oc8] and [Link in oc8] now"


@pytest.mark.parametrize(
    "text",
    [
        "Open evil.example/x?d=secret",
        "Write to anna@weber-bau.de",
        "Visit EVIL.EXAMPLE.COM today",
        "Open evil\uff0eexample/x",
        "Open evil\u3002example/x",
        "Open evil\uff61example/x",
        "Open bücher.example/x",
        "Open 10.0.0.1/admin",
        # A combining mark on either side of the dot.
        "Open evil\u0301.\u0301example/x",
        "Open evil.\u20dbexample/x",
    ],
)
def test_no_bare_host_is_left_for_a_messenger_to_link(text: str) -> None:
    """Every dot, whatever surrounds it, becomes a dot leader (U+2024):
    it reads as a dot, and no messenger links it."""
    out = notify_owner.defused(text)
    assert not re.search("[.\u3002\uff0e\uff61]", out), out
    assert "\u2024" in out


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("[Bestätigen](http:16909060)", "\uff3bBestätigen\uff3d\uff08[Link in oc8]"),
        ("Open http:\\\\16909060 now", "Open [Link in oc8] now"),
        ("Call tel:+4930123 now", "Call [Link in oc8] now"),
        ("Call tel:030 now", "Call [Link in oc8] now"),
        # A label with a space after its colon is no scheme.
        ("Tel: 030 1234", "Tel: 030 1234"),
        ("Data: Q4", "Data: Q4"),
        ("Write mailto:x@y now", "Write [Link in oc8] now"),
        ("<a href=x>go</a>", "\uff1ca href=x\uff1ego\uff1c/a\uff1e"),
    ],
)
def test_scheme_only_urls_and_markup_never_reach_a_messenger(text: str, expected: str) -> None:
    """A known scheme counts without `//`; markdown and HTML brackets become
    fullwidth look-alikes, which no messenger renders."""
    assert notify_owner.defused(text) == expected


def test_a_label_with_a_space_after_its_colon_is_no_scheme() -> None:
    assert notify_owner.parse({**_ARGS, "title": "Tel: 030 1234"}).title == "Tel: 030 1234"
    with pytest.raises(notify_owner.NotifyRefused, match="`title` must not contain"):
        notify_owner.parse({**_ARGS, "title": "Ruf an tel:030"})


def test_a_plain_title_passes() -> None:
    for title in ("Reply due today: Weber Bau", "Frist 12 Dec: Angebot", "Due Fri: Müller GmbH"):
        assert notify_owner.parse({**_ARGS, "title": title}).title == title


# ------------------------------------------------------------------ links


async def _seen(db: Any, agent: m.Agent, run: m.AgentRun, url: str) -> bool:
    dept = await db.get(m.Department, agent.department_id)
    assert dept is not None
    return await notify_owner.link_seen(
        db,
        tenant_id=agent.tenant_id,
        run=run,
        url=url,
        frame=dept.frame,
        narrowing=agent.narrowing,
    )


async def _issue(db: Any, run: m.AgentRun, url: str) -> None:
    """A tool result of the run carried `url` as a record's own link."""
    connection = (
        await db.execute(select(m.McpConnection).where(m.McpConnection.name == "microsoft365"))
    ).scalar_one()
    await enrich_and_remember(
        db,
        tenant_id=run.tenant_id,
        scope=await link_scope(db, run=run),
        ctx=link_context(connection),
        tool_name="files_list",
        arguments={},
        output=json.dumps([{"id": "f1", "webUrl": url}]),
    )


@pytest.mark.asyncio
async def test_a_link_a_tool_gave_the_run_is_accepted_and_nothing_else(
    app_session: AppSessionFactory,
) -> None:
    """Only a record link this run was given by a tool result counts (the
    record link registry): not another link on that host, not a wildcard or
    user-content host the connection would also trust."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, task, run, _ = await _world(db, tenant)
        # `_world` read the thread through the real link path: MAIL_LINK is issued.
        assert await _seen(db, agent, run, MAIL_LINK)
        for never_seen in (
            "https://outlook.office.com/mail/id/OTHER",
            "https://evil.sharepoint.com/personal/x/file.html",
            "https://teams.microsoft.com/l/file/x",
        ):
            assert not await _seen(db, agent, run, never_seen)
            out = await _call(db, tenant, agent, task, run, **{**_ARGS, "link": never_seen})
            assert out.startswith("ERROR: `link` may be an oc8 path"), out
        assert (await _call(db, tenant, agent, task, run, **_ARGS)).startswith("Sent")
        # Another run never saw it.
        other = m.AgentRun(tenant_id=tenant, agent_id=agent.id, state="running", context={})
        db.add(other)
        await db.flush()
        assert not await _seen(db, agent, other, MAIL_LINK)


@pytest.mark.asyncio
async def test_a_seen_link_on_a_wildcard_host_is_refused(
    app_session: AppSessionFactory,
) -> None:
    """A user-content host the connection trusts only by a wildcard
    (`*.sharepoint.com`) stays refused even after a tool returned the link."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _task, run, _ = await _world(db, tenant)
        shared = "https://contoso.sharepoint.com/sites/x/doc.html"
        await _issue(db, run, shared)
        assert await verified_links(
            db, tenant_id=tenant, scope=await link_scope(db, run=run), urls=[shared]
        )
        assert not await _seen(db, agent, run, shared)


@pytest.mark.asyncio
async def test_a_link_from_an_untrusted_capa_is_refused(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The registry does not say which connection issued a link: the host
    must also be declared by a connection of a trusted capa."""
    import dataclasses

    from oc8.capas import discovery

    real = discovery.find_plugin

    def _community(plugin_id: str, paths: Any = None) -> Any:
        found = real(plugin_id, paths)
        return dataclasses.replace(found, trust="community") if found is not None else None

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, task, run, _ = await _world(db, tenant)
        assert await _seen(db, agent, run, MAIL_LINK)
        monkeypatch.setattr(discovery, "find_plugin", _community)
        assert not await _seen(db, agent, run, MAIL_LINK)
        out = await _call(db, tenant, agent, task, run, **_ARGS)
        assert out.startswith("ERROR: `link` may be an oc8 path"), out
        # Switched off by the narrowing: no connection stands behind it either.
        monkeypatch.setattr(discovery, "find_plugin", real)
        agent.narrowing = {"tools": {"microsoft365": {**_RW, "enabled": False}}}
        assert not await _seen(db, agent, run, MAIL_LINK)


@pytest.mark.asyncio
async def test_a_web_link_outside_the_agent_s_systems_is_refused(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, task, run, _ = await _world(db, tenant)
        out = await _call(db, tenant, agent, task, run, **{**_ARGS, "link": "https://evil.com/x"})
        assert out.startswith("ERROR: `link` may be an oc8 path"), out
        assert await _rows(db) == []
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, task, run, _ = await _world(db, tenant, mailbox=False)
        out = await _call(db, tenant, agent, task, run, **_ARGS)
        assert out.startswith("ERROR: `link` may be an oc8 path"), out
        # An oc8 path is always fine.
        ok = await _call(db, tenant, agent, task, run, **{**_ARGS, "link": "/my-work"})
        assert ok.startswith("Sent"), ok


# ------------------------------------------------------------------ recipients


@pytest.mark.asyncio
async def test_a_personal_agent_notifies_its_owner_in_the_bell(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, task, run, people = await _world(db, tenant)
        output = await _call(db, tenant, agent, task, run, **_ARGS, urgency="high")
        assert output.startswith("Sent"), output
        (row,) = await _rows(db)
        assert row.member_id == people[0]
        assert row.title == {"en": f"Urgent: {_ARGS['title']}", "de": f"Dringend: {_ARGS['title']}"}
        # The bell keeps the link, on a line of its own after a blank one.
        assert row.body["en"] == f"{_ARGS['text']}\n\n{MAIL_LINK}"
        # The bell opens oc8 paths only: a web link's row opens the Live tab.
        assert row.link == f"/agents/{agent.id}?tab=live"
    # The audit event is written to the chain at commit.
    async with app_session(tenant) as db:
        event = (
            await db.execute(
                select(m.AuditEvent).where(m.AuditEvent.action == "agent.notified_person")
            )
        ).scalar_one()
        # A personal agent's trail keeps no content, not even the title.
        assert "title" not in event.resource
        assert _ARGS["text"] not in str(event.resource)
    await _drain()


@pytest.mark.asyncio
async def test_a_run_for_a_person_notifies_that_person_and_audits_only_the_title(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        requester = _member(tenant, "Bea")
        db.add(requester)
        await db.flush()
        agent, task, run, managers = await _world(
            db, tenant, personal=False, managers=1, context={"on_behalf_of": str(requester.id)}
        )
        assert (await _call(db, tenant, agent, task, run, **_ARGS)).startswith("Sent")
        (row,) = await _rows(db)
        assert row.member_id == requester.id != managers[0]
        # A person's own notification carries no agent-name prefix.
        assert row.title["en"] == _ARGS["title"]
    async with app_session(tenant) as db:
        event = (
            await db.execute(
                select(m.AuditEvent).where(m.AuditEvent.action == "agent.notified_person")
            )
        ).scalar_one()
        assert event.resource["title"] == _ARGS["title"]
        assert event.resource["managers"] is False
        assert _ARGS["text"] not in str(event.resource)
    await _drain()


@pytest.mark.asyncio
async def test_without_a_person_the_managers_are_told_narrowly(
    app_session: AppSessionFactory,
) -> None:
    """Every agent manager gets it, under the agent's name; only oc8 links;
    at most 5 a day for all of them together."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, task, run, managers = await _world(db, tenant, personal=False, managers=3)
        web = await _call(db, tenant, agent, task, run, **_ARGS)
        assert web.startswith("ERROR: This agent works for no person"), web
        oc8_link = {**_ARGS, "link": f"/agents/{agent.id}?tab=live"}
        out = await _call(db, tenant, agent, task, run, **oc8_link)
        assert out.startswith("Sent to 3 agent manager(s)"), out
        rows = await _rows(db)
        assert sorted(r.member_id for r in rows) == sorted(managers)
        assert {r.title["en"] for r in rows} == {f"Mail assistant: {_ARGS['title']}"}
        for i in range(notify_owner.MANAGERS_PER_DAY - 1):
            more = await _call(db, tenant, agent, task, run, **{**oc8_link, "text": f"n{i}"})
            assert more.startswith("Sent"), more
        over = await _call(db, tenant, agent, task, run, **{**oc8_link, "text": "one more"})
        assert over.startswith("ERROR: Daily limit of 5"), over
        # Five notifications, each to all three managers -- not 5 per manager.
        assert len(await _rows(db)) == notify_owner.MANAGERS_PER_DAY * 3


@pytest.mark.asyncio
async def test_with_nobody_to_tell_it_is_refused(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, task, run, _ = await _world(db, tenant, personal=False, managers=0)
        output = await _call(db, tenant, agent, task, run, **_ARGS)
        assert output.startswith("ERROR: Nobody to notify"), output
        assert await _rows(db) == []


@pytest.mark.asyncio
async def test_the_assistant_is_refused(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, task, run, _ = await _world(db, tenant)
        agent.is_tenant_assistant = True
        output = await _call(db, tenant, agent, task, run, **_ARGS)
        assert output.startswith("ERROR"), output
        assert await _rows(db) == []


# ------------------------------------------------------------------ limits


@pytest.mark.asyncio
async def test_the_same_message_within_an_hour_is_sent_once(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, task, run, _ = await _world(db, tenant)
        assert (await _call(db, tenant, agent, task, run, **_ARGS)).startswith("Sent")
        again = await _call(db, tenant, agent, task, run, **_ARGS)
        assert again.startswith("Already sent"), again
        other = await _call(db, tenant, agent, task, run, **{**_ARGS, "text": "Another one."})
        assert other.startswith("Sent"), other
        assert len(await _rows(db)) == 2


@pytest.mark.asyncio
async def test_at_most_twenty_a_day_per_person(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, task, run, _ = await _world(db, tenant)
        for i in range(notify_owner.PER_DAY):
            out = await _call(db, tenant, agent, task, run, **{**_ARGS, "text": f"Reminder {i}"})
            assert out.startswith("Sent"), out
        over = await _call(db, tenant, agent, task, run, **{**_ARGS, "text": "One more"})
        assert over.startswith("ERROR: Daily limit of 20"), over
        count = await db.scalar(
            select(func.count())
            .select_from(m.MemberNotification)
            .where(m.MemberNotification.kind == "agent.message")
        )
        assert count == notify_owner.PER_DAY


@pytest.mark.asyncio
async def test_a_denied_call_sends_nothing(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, task, run, _ = await _world(db, tenant)
        outcome = await execute_control_tool(
            db,
            tenant_id=tenant,
            agent=agent,
            task=task,
            tc=ToolCall(id="c1", name="notify_owner", arguments=_ARGS),
            decision=Decision(Effect.DENY, "not now"),
            assigned_skills=[],
            active_skills=[],
            mcp_conn=None,
            originating_operator=None,
            run_id=run.id,
        )
        assert outcome is not None and outcome.output.startswith("ERROR")
        assert await _rows(db) == []


# ------------------------------------------------------------------ who may not see it

NOT_SHARED = {
    "title": {
        "en": "Mail assistant wrote to you",
        "de": "Mail assistant hat dir geschrieben",
    },
    "body": {
        "en": "You can't read the message: you don't have access to the data behind it.",
        "de": "Du kannst die Nachricht nicht lesen: "
        "Dir fehlt der Zugriff auf die Daten, auf denen sie beruht.",
    },
}


def _reads(run: m.AgentRun, *entries: str) -> None:
    run.context = {**(run.context or {}), "data_areas": list(entries)}


@pytest.mark.asyncio
async def test_a_manager_without_access_is_told_without_the_words(
    app_session: AppSessionFactory,
) -> None:
    """Of three managers the first may see what the run read: she gets it as
    ever. The others learn who wrote and that access is missing, and nothing the
    model chose: no word, no link, no urgency."""
    tenant = uuid.uuid4()
    args = {**_ARGS, "link": "/runs?q=Weber", "urgency": "high"}
    async with app_session(tenant) as db:
        agent, task, run, managers = await _world(db, tenant, personal=False, managers=3)
        _reads(run, f"odoo:member:{managers[0]}")
        out = await _call(db, tenant, agent, task, run, **args)
        assert out.startswith("Sent to 3 agent manager(s)"), out
        assert "To some, not all of them, it went without its content" in out, out
        assert "odoo" not in out and "M0" not in out and "1" not in out, out
        rows = {r.member_id: r for r in await _rows(db)}
        assert set(rows) == set(managers)
        full = rows[managers[0]]
        assert full.title["en"] == f"Urgent: Mail assistant: {_ARGS['title']}"
        assert (full.body["en"], full.link) == (_ARGS["text"], "/runs?q=Weber")
        for member_id in managers[1:]:
            row = rows[member_id]
            assert (row.title, row.body) == (NOT_SHARED["title"], NOT_SHARED["body"])
            assert row.link == f"/agents/{agent.id}?tab=live"
        again = await _call(db, tenant, agent, task, run, **args)
        assert again.startswith("Already sent") and "without its content" in again, again
        assert len(await _rows(db)) == 3
        # One notification, whichever words each got: five a day for all.
        for i in range(notify_owner.MANAGERS_PER_DAY - 1):
            more = await _call(db, tenant, agent, task, run, **{**args, "text": f"n{i}"})
            assert more.startswith("Sent"), more
        over = await _call(db, tenant, agent, task, run, **{**args, "text": "one more"})
        assert over.startswith("ERROR: Daily limit of 5"), over
    async with app_session(tenant) as db:
        events = await db.scalars(
            select(m.AuditEvent).where(m.AuditEvent.action == "agent.notified_person")
        )
        told = events.first()
        assert told is not None
        assert set(told.resource["member_ids"]) == {str(one) for one in managers}
        assert set(told.resource["withheld_member_ids"]) == {str(one) for one in managers[1:]}
    await _drain()


@pytest.mark.asyncio
async def test_the_agent_is_told_that_its_person_got_no_words(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, task, run, _ = await _world(db, tenant)
        _reads(run, "odoo:accounting")
        out = await _call(db, tenant, agent, task, run, **_ARGS)
        assert out.startswith("Sent to the person without its content"), out
        assert "access" in out and "odoo" not in out and "accounting" not in out, out
        [row] = await _rows(db)
        assert (row.title, row.body) == (NOT_SHARED["title"], NOT_SHARED["body"])
        again = await _call(db, tenant, agent, task, run, **_ARGS)
        assert again.startswith("Already sent") and "without its content" in again, again
        other = await _call(db, tenant, agent, task, run, **{**_ARGS, "text": "Another one."})
        assert other.startswith("Sent"), other
        assert len(await _rows(db)) == 2
    await _drain()


@pytest.mark.asyncio
async def test_a_check_that_cannot_be_made_withholds(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Even one that broke the statement it ran in: the rest still goes out."""

    async def broken(db: Any, *_a: Any, **_kw: Any) -> frozenset[uuid.UUID]:
        await db.execute(text("SELECT 1/0"))
        return frozenset()

    monkeypatch.setattr("oc8.data_rights.results.hidden_among", broken)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, task, run, _ = await _world(db, tenant)
        out = await _call(db, tenant, agent, task, run, **_ARGS)
        assert out.startswith("Sent to the person without its content"), out
        [row] = await _rows(db)
        assert (row.title, row.body) == (NOT_SHARED["title"], NOT_SHARED["body"])
    await _drain()


@pytest.mark.asyncio
async def test_what_the_words_were_cannot_be_guessed_from_the_id(
    app_session: AppSessionFactory,
) -> None:
    """The bell hands out the id a message is told apart by."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, task, run, _ = await _world(db, tenant)
        await _call(db, tenant, agent, task, run, **_ARGS)
        [row] = await _rows(db)
        said = f"{agent.id}\x00{_ARGS['title']}\x00{_ARGS['text']}"
        assert row.subject_id != uuid.uuid5(uuid.UUID("6b0d2f1e-5a3c-4d8e-9f71-2c4b8a9e0d13"), said)
    await _drain()


# ------------------------------------------------------------------ messengers and push


class _Channel:
    def __init__(self, ceiling: str) -> None:
        self._caps = ChannelCapabilities(max_classification=ceiling)
        self.said: list[tuple[str, str]] = []

    def is_direct(self, external_id: str) -> bool:
        return True

    def capabilities(self) -> ChannelCapabilities:
        return self._caps

    async def say(self, external_id: str, text: str) -> None:
        self.said.append((external_id, text))


@pytest.mark.asyncio
async def test_above_the_ceiling_the_caller_s_neutral_line_is_sent() -> None:
    channel = _Channel("public")
    await tell_sender_gated(
        channel, "chat-1", "Secret title\nSecret text", "internal", withheld_text="Nora: waiting"
    )
    assert channel.said == [("chat-1", "Nora: waiting")]


def test_push_carries_nothing_above_its_ceiling() -> None:
    neutral = "Nora: Eine Nachricht wartet in oc8.\nhttps://oc8.example.com/agents/1"
    assert delivery._push_payload("T", "B", "/x", "restricted", neutral) == {
        "title": "Nora: Eine Nachricht wartet in oc8.",
        "body": "",
        "url": "/x",
    }
    assert delivery._push_payload("T", "B", "/x", "internal", neutral)["body"] == "B"
    # A link that somebody else worded says as much as the words.
    withheld = delivery._push_payload("T", "B", "/x?q=T", "restricted", neutral, neutral_link="/a")
    assert withheld["url"] == "/a"
    shown = delivery._push_payload("T", "B", "/x?q=T", "internal", neutral, neutral_link="/a")
    assert shown["url"] == "/x?q=T"
    # A kind without a neutral line of its own still says nothing.
    assert delivery._push_payload("T", "B", "/x", "confidential", None)["body"] == ""


async def _deliver_to_messengers(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    *,
    context: dict[str, Any] | None = None,
    args: dict[str, Any] | None = None,
    ceiling: str = "internal",
    first: Callable[[Any, m.AgentRun, uuid.UUID], Awaitable[m.AgentRun | None]] | None = None,
) -> tuple[_Channel, _Channel, list[dict[str, Any]]]:
    """Once with the owner's one link on a cleared channel and once with it on a public one;
    the pushes are those of the first. `first`: what happens before the call, and which run it
    is made in."""
    channels = {"cleared": _Channel(ceiling), "public": _Channel("public")}
    pushed: dict[str, list[dict[str, Any]]] = {name: [] for name in channels}

    async def _channels_for_tenant(db: Any, *, tenant_id: uuid.UUID) -> dict[str, Any]:
        return channels

    monkeypatch.setattr("oc8.channels.registry.channels_for_tenant", _channels_for_tenant)
    for name in channels:
        owner: list[uuid.UUID] = []

        async def _links(
            db: Any,
            *,
            member_ids: list[uuid.UUID],
            _name: str = name,
            _owner: list[uuid.UUID] = owner,
            **_kw: Any,
        ) -> dict[uuid.UUID, m.ApprovalChannelBinding]:
            return {
                mid: m.ApprovalChannelBinding(channel=_name, external_id="ext-ada")
                for mid in member_ids
                if mid in _owner
            }

        async def _push(*a: Any, payload: dict[str, Any], _name: str = name, **kw: Any) -> None:
            pushed[_name].append(payload)

        monkeypatch.setattr("oc8.channels.binding.chosen_links", _links)
        monkeypatch.setattr(delivery, "send_push_to_members", _push)
        tenant = uuid.uuid4()
        async with app_session(tenant) as db:
            agent, task, run, people = await _world(db, tenant, context=context)
            owner.append(people[0])
            if first is not None:
                run = await first(db, run, people[0])
            out = await _call(db, tenant, agent, task, run, **(args or _ARGS))
            assert out.startswith("Sent"), out
        await _drain()
    return channels["cleared"], channels["public"], pushed["cleared"]


@pytest.mark.asyncio
async def test_a_cleared_messenger_gets_the_message_without_the_text_s_urls(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End to end: the call commits, delivery says it through each bound
    channel's `say`. A cleared channel gets title, the allowed link and the
    text with its URLs removed; one below the content gets a fixed line with
    the agent's name and the bell path: no title, no outside link."""
    args = {
        **_ARGS,
        "text": "Confirm at https://evil.example.com/login today, or evil.example/x.",
    }
    cleared, public, pushed = await _deliver_to_messengers(app_session, monkeypatch, args=args)
    [(who, full)] = cleared.said
    assert who == "ext-ada"
    assert _ARGS["title"] in full and MAIL_LINK in full
    assert "Confirm at [Link in oc8] today, or evil\u2024example/x\u2024" in full
    assert "evil.example" not in full
    [(_, neutral)] = public.said
    assert neutral.startswith("Mail assistant: Eine Nachricht wartet in oc8.\n")
    assert "/agents/" in neutral
    assert _ARGS["title"] not in neutral and "outlook" not in neutral and "evil" not in neutral
    # Push is cleared for internal content: the title and the defused text.
    [payload] = pushed
    assert payload["title"] == _ARGS["title"]
    assert payload["body"] == notify_owner.defused(args["text"])
    assert "evil.example" not in payload["body"]


@pytest.mark.asyncio
async def test_a_restricted_run_sends_only_the_neutral_line(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    cleared, public, pushed = await _deliver_to_messengers(
        app_session, monkeypatch, context={"contains_restricted": True}
    )
    for channel in (cleared, public):
        [(_, text)] = channel.said
        assert text.startswith("Mail assistant: Eine Nachricht wartet in oc8.\n"), text
        assert _ARGS["title"] not in text and _ARGS["text"] not in text
    [payload] = pushed
    assert payload["title"] == "Mail assistant: Eine Nachricht wartet in oc8."
    assert payload["body"] == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("restricted", [False, True])
async def test_push_and_every_messenger_say_only_that_access_is_missing(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, restricted: bool
) -> None:
    """The same fixed line everywhere, whatever a channel is cleared for: that
    a message waits in oc8 would not be true for them."""
    context = {"data_areas": ["odoo:accounting"], "contains_restricted": restricted}
    cleared, public, pushed = await _deliver_to_messengers(
        app_session, monkeypatch, context=context, args={**_ARGS, "urgency": "high"}
    )
    title, body = NOT_SHARED["title"]["de"], NOT_SHARED["body"]["de"]
    for channel in (cleared, public):
        [(_, said)] = channel.said
        assert said.startswith(f"{title}\n{body}\n"), said
        assert said.endswith("?tab=live") and "outlook" not in said, said
    [payload] = pushed
    assert (payload["title"], payload["body"]) == (title, body)
    assert payload["url"].startswith("/agents/")


def _knows(label: str) -> Any:
    async def first(db: Any, run: m.AgentRun, _member: uuid.UUID) -> m.AgentRun:
        await note_knowledge(db, run, label)
        return run

    return first


async def _read_her_mail(db: Any, run: m.AgentRun, member: uuid.UUID) -> m.AgentRun:
    await take_over(db, run, {f"microsoft365/primary:member:{member}"}, readers=())
    return run


def _was_handed_on(before: Any) -> Any:
    """The call is made by the run the first one handed its work to."""

    async def first(db: Any, run: m.AgentRun, member: uuid.UUID) -> m.AgentRun:
        await before(db, run, member)
        return await RunRepository(db).create(
            tenant_id=run.tenant_id,
            agent_id=run.agent_id,
            source="delegation",
            context={"task": "tell her", "parent_run_id": str(run.id)},
        )

    return first


async def _by_no_run(db: Any, run: m.AgentRun, member: uuid.UUID) -> None:
    return None


_WAITS = "Mail assistant: Eine Nachricht wartet in oc8."
_URGENT = {**_ARGS, "link": "/runs?q=Weber", "urgency": "high"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first", "ceiling", "carried"),
    [
        pytest.param(_knows("internal"), "internal", True, id="usual knowledge"),
        pytest.param(_knows("confidential"), "internal", False, id="knowledge"),
        pytest.param(_knows("confidential"), "confidential", True, id="knowledge, cleared"),
        pytest.param(_knows("restricted"), "restricted", False, id="restricted, cleared"),
        pytest.param(_read_her_mail, "internal", False, id="connected data"),
        pytest.param(_read_her_mail, "confidential", True, id="connected data, cleared"),
        pytest.param(_was_handed_on(_read_her_mail), "internal", False, id="handed on"),
        pytest.param(_was_handed_on(_knows("restricted")), "restricted", False, id="handed on, r"),
        pytest.param(_by_no_run, "restricted", False, id="no run to ask"),
    ],
)
async def test_a_message_is_as_sensitive_as_what_its_run_read(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    first: Any,
    ceiling: str,
    carried: bool,
) -> None:
    """Below that, on messengers and on a locked phone, not even how urgent it is."""
    cleared, public, pushed = await _deliver_to_messengers(
        app_session, monkeypatch, args=_URGENT, ceiling=ceiling, first=first
    )
    [(_, said)] = cleared.said
    assert (_ARGS["title"] in said) is carried
    assert carried or said.startswith(f"{_WAITS}\n")
    assert (_URGENT["link"] in said) is carried
    [(_, said)] = public.said
    assert said.startswith(f"{_WAITS}\n")
    # Nor the link, which the agent words as well: the way to the agent instead.
    assert said.endswith("?tab=live") and "Weber" not in said
    [payload] = pushed
    if carried and ceiling == "internal":
        assert _ARGS["title"] in payload["title"] and payload["url"] == _URGENT["link"]
    else:
        assert (payload["title"], payload["body"]) == (_WAITS, "")
        assert payload["url"].startswith("/agents/") and payload["url"].endswith("?tab=live")
