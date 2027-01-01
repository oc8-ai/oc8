"""An organisation as a messenger meets it, for tests that go the whole way: every message
and every tap comes in by `process_inbound`, every turn runs as the worker runs it, and only
the model's words are made up. The messenger and the system behind Oscar are invented ones."""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import Any, Final

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.approvals import raise_approval
from oc8.authz.permissions import COPILOT_USE
from oc8.channels.binding import issue_code
from oc8.channels.dispatch import process_inbound
from oc8.channels.notice import (
    ApprovalNotice,
    ChannelCapabilities,
    ChannelDecision,
    ChannelFreeText,
    ChannelLink,
)
from oc8.modelrouter import ToolCall
from oc8.notifications.service import wait_for_deliveries
from oc8.runtime.executor import execute_run
from oc8.runtime.queue import RunMessage
from tests.agent.test_engine_direct_access import _Stream
from tests.agent.test_engine_parallel_reads import _RecordingServer
from tests.channels.test_what_a_phone_may_do import _role
from tests.conftest import AppSessionFactory
from tests.connections.own_login import KEY, Opened, bridges, own_office
from tests.copilot.direct_access_helpers import DirectOffice

PHONE: Final = "zz_phone"
TABLET: Final = "zz_tablet"
ACK: Final = "Bin dran, melde mich gleich."
REFUSED: Final = "this sender may not decide anything here"
NOT_YOURS: Final = "You're not authorized to decide this."

READ: Final = ToolCall(id="r1", name="search_records", arguments={"q": "Berger"})
CHANGE: Final = ToolCall(id="w1", name="update_record", arguments={"id": 7, "text": "Guten Tag"})

_KINDS: Final[dict[str, Callable[..., Any]]] = {
    "link": ChannelLink,
    "tap": ChannelDecision,
    "text": ChannelFreeText,
}


@dataclass
class SaysNotIfDirect:
    """A messenger whose capa cannot say whether an account is one person's chat."""

    channel_id: str = PHONE
    caps: ChannelCapabilities = field(
        default_factory=lambda: ChannelCapabilities(
            max_classification="confidential", max_text=4000, returns_mark=True, renders_hint=True
        )
    )
    shown: list[tuple[str, ApprovalNotice]] = field(default_factory=list)
    closed: list[tuple[str, str]] = field(default_factory=list)
    said: list[tuple[str, str]] = field(default_factory=list)
    pointed: list[str] = field(default_factory=list)

    def capabilities(self) -> ChannelCapabilities:
        return self.caps

    async def verify_inbound(self, *, headers: dict[str, str], body: bytes) -> bool:
        return headers.get("x-zz-signature") == "good"

    def parse_inbound(self, update: dict[str, Any]) -> Any:
        said = dict(update)
        kind, group = said.pop("kind"), said.pop("group", None)
        if kind == "tap":
            said["approval_id"] = uuid.UUID(str(said["approval_id"]))
        return _KINDS[kind](direct=group is None, **said)

    def asked_in(self, update: dict[str, Any]) -> str | None:
        return update.get("group")

    async def point_to_direct_chat(self, update: dict[str, Any]) -> None:
        self.pointed.append(update["group"])

    def text_size(self, notice: ApprovalNotice) -> int:
        return len(notice.detail) + sum(len(f.value) for f in notice.fields)

    async def deliver(self, notice: ApprovalNotice, *, external_id: str) -> str | None:
        self.shown.append((external_id, notice))
        return f"msg-{len(self.shown)}"

    async def withdraw(
        self, notice: ApprovalNotice, *, external_id: str, handle: str | None, outcome: str
    ) -> None:
        self.closed.append((external_id, outcome))

    async def say(self, external_id: str, text: str) -> None:
        self.said.append((external_id, text))

    @property
    def mark(self) -> str:
        """Of the button shown last."""
        return self.shown[-1][1].mark if self.shown else ""


class Messenger(SaysNotIfDirect):
    def is_direct(self, external_id: str) -> bool:
        return not external_id.startswith("group")


@dataclass
class House:
    """Anna is a plain member in no department, with a login of her own to the system."""

    app_session: AppSessionFactory
    office: DirectOffice
    channels: dict[str, Any]
    server: _RecordingServer
    opened: Opened
    model: _Stream
    #: What the system answers, by tool, instead of the usual.
    answers: dict[str, str] = field(default_factory=dict)

    @property
    def tenant(self) -> uuid.UUID:
        return self.office.tenant

    @property
    def anna(self) -> uuid.UUID:
        return self.office.member_id

    @property
    def phone(self) -> Any:
        return self.channels[PHONE]

    @property
    def made(self) -> list[str]:
        """What the system was asked to do."""
        return [name for name, _ in self.server.calls]

    # ------------------------------------------------------------------ people

    async def joins(self, name: str, **stored: Any) -> uuid.UUID:
        """Somebody who signed in just now as a plain member, unless `stored` says more."""
        now = dt.datetime.now(dt.UTC)
        async with self.app_session(self.tenant) as db:
            seen = {"last_token_role": "member", "last_seen_at": now, "last_token_role_at": now}
            row = m.OrgMember(
                tenant_id=self.tenant,
                subject=name,
                subject_uuid=uuid.uuid4(),
                display_name=name.title(),
                **{**seen, **stored},
            )
            db.add(row)
            await db.flush()
            return row.id

    async def role(self, name: str, *permissions: str) -> uuid.UUID:
        """A role of the organisation's own, or without `permissions` the one built in."""
        async with self.app_session(self.tenant) as db:
            return await _role(db, self.tenant, name, *permissions)

    async def code(self, member: uuid.UUID, on: str = PHONE) -> str:
        async with self.app_session(self.tenant) as db:
            row = await db.get_one(m.OrgMember, member)
            made = await issue_code(
                db, tenant_id=self.tenant, user_id=row.subject_uuid, channel=on, member_id=row.id
            )
            assert made.code is not None
            return made.code

    async def links(self, member: uuid.UUID, account: str, on: str = PHONE) -> None:
        await self.sends("link", account, on=on, code=await self.code(member, on))
        assert await self.linked(account, on) == member, self.channels[on].said
        self.channels[on].said.clear()

    async def linked(self, account: str, on: str = PHONE) -> uuid.UUID | None:
        """Whose the account is."""
        link = m.ApprovalChannelBinding
        async with self.app_session(self.tenant) as db:
            found: uuid.UUID | None = await db.scalar(
                select(link.member_id).where(
                    link.channel == on, link.external_id == account, link.revoked_at.is_(None)
                )
            )
            return found

    async def unlinks(self, account: str = "anna-1") -> None:
        async with self.app_session(self.tenant) as db:
            for link in await db.scalars(select(m.ApprovalChannelBinding)):
                if link.external_id == account:
                    link.revoked_at = dt.datetime.now(dt.UTC)

    async def changes(self, row: type[Any], id_: uuid.UUID, **fields: Any) -> None:
        async with self.app_session(self.tenant) as db:
            stored = await db.get_one(row, id_)
            for name, value in fields.items():
                setattr(stored, name, value)

    async def team(self, name: str = "Vertrieb") -> uuid.UUID:
        async with self.app_session(self.tenant) as db:
            row = m.Department(tenant_id=self.tenant, name=name, frame={})
            db.add(row)
            await db.flush()
            return row.id

    async def agent(self, team: uuid.UUID, name: str = "Nora") -> uuid.UUID:
        async with self.app_session(self.tenant) as db:
            row = m.Agent(tenant_id=self.tenant, department_id=team, name=name, status="idle")
            db.add(row)
            await db.flush()
            return row.id

    # --------------------------------------------------------------- messages

    async def sends(self, kind: str, account: str, *, on: str = PHONE, **said: Any) -> None:
        async with self.app_session(self.tenant) as db:
            await process_inbound(
                db,
                self.channels[on],
                tenant_id=self.tenant,
                channel=on,
                update={"kind": kind, "external_id": account, **said},
            )
        await wait_for_deliveries(within_s=20)

    async def writes(self, text: str, account: str = "anna-1", **more: Any) -> list[str]:
        """What they are told at once."""
        before = len(self.phone.said)
        await self.sends("text", account, text=text, **more)
        return [said for _, said in self.phone.said[before:]]

    async def taps(
        self, card: uuid.UUID, account: str = "anna-1", *, on: str = PHONE, **decision: Any
    ) -> list[str]:
        """The button shown last on the phone, unless `mark` says another."""
        impl = self.channels[on]
        before = len(impl.said)
        said = {"verdict": "approve", "mark": self.phone.mark, **decision}
        await self.sends("tap", account, on=on, approval_id=str(card), **said)
        return [text for _, text in impl.said[before:]]

    # ------------------------------------------------------------------- work

    async def works(
        self, *script: Any, meanwhile: Callable[[], Awaitable[None]] | None = None
    ) -> None:
        """Every run that waits for a worker, with these words of the model's. `meanwhile`
        happens while the system answers."""
        self.model.script[:] = list(script)
        plain = _RecordingServer.call

        async def call(name: str, arguments: dict[str, Any]) -> str:
            if meanwhile is not None:
                await meanwhile()
            usual = await plain(self.server, name, arguments)
            return self.answers.get(name, usual)

        self.server.call = call  # type: ignore[method-assign]
        for run in [one for one in await self.runs() if one.state == "queued"]:
            await execute_run(
                RunMessage(
                    run_id=str(run.id),
                    tenant_id=str(self.tenant),
                    entry_id="0-0",
                    redelivered=False,
                )
            )
        await wait_for_deliveries(within_s=20)

    async def runs(self) -> list[m.AgentRun]:
        async with self.app_session(self.tenant) as db:
            return list(await db.scalars(select(m.AgentRun).order_by(m.AgentRun.created_at)))

    async def newest(self) -> m.AgentRun:
        return (await self.runs())[-1]

    async def cards(self) -> list[m.ApprovalRequest]:
        row = m.ApprovalRequest
        async with self.app_session(self.tenant) as db:
            return list(await db.scalars(select(row).order_by(row.created_at, row.id)))

    async def status(self, card: uuid.UUID) -> str:
        async with self.app_session(self.tenant) as db:
            return str((await db.get_one(m.ApprovalRequest, card)).status)

    async def raises(self, team: uuid.UUID | None, agent: uuid.UUID) -> uuid.UUID:
        """A card of a department's."""
        async with self.app_session(self.tenant) as db:
            card = await raise_approval(
                db,
                tenant_id=self.tenant,
                agent_id=agent,
                task_id=None,
                department_id=team,
                action_type="tool_send",
                title="Nora wants to call zz_send",
                payload={"tool": "zz_send", "arguments": {"to": "a"}, "connection_id": None},
            )
            made = card.id
        await wait_for_deliveries(within_s=20)
        return made

    def limits(self, ceiling: str) -> None:
        self.phone.caps = replace(self.phone.caps, max_classification=ceiling)


async def build(app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch) -> House:
    """`own_login.ship` has to have put the system on disk before."""
    channels: dict[str, Any] = {PHONE: Messenger(), TABLET: Messenger(channel_id=TABLET)}

    async def found(_db: Any, *, tenant_id: uuid.UUID) -> dict[str, Any]:
        return channels

    monkeypatch.setattr("oc8.channels.registry.channels_for_tenant", found)
    server = _RecordingServer(delay_s=0)
    opened, _bus, model = bridges(monkeypatch, server, [])
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await own_office(db, tenant)
        role = await _role(db, tenant, "Büro", COPILOT_USE)
        (await db.get_one(m.OrgMember, office.member_id)).role_id = role
    house = House(app_session, office, channels, server, opened, model)
    await house.links(office.member_id, "anna-1")
    return house


__all__ = ["CHANGE", "KEY", "READ", "House", "Messenger", "SaysNotIfDirect", "build"]
