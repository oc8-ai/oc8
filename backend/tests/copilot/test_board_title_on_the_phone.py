"""The title of a dashboard is an agent's wording, out of a chat that may have read
anything: neither a messenger nor the locked phone gets it when it is made or shared."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest

from oc8 import models as m
from oc8.boards.sharing import share_board
from oc8.channels.notice import ChannelCapabilities
from oc8.config import get_settings
from oc8.copilot.models import CopilotProposal
from oc8.data_rights.touched import note_knowledge
from oc8.notifications import push, service
from tests.conftest import AppSessionFactory
from tests.copilot.builder_helpers import builder_office
from tests.copilot.test_builder_boards import SPEC, _apply
from tests.copilot.test_builder_tools import _call, _producer_and_board, _run

pytestmark = pytest.mark.asyncio

OWES = "Carl owes 4,200 EUR"


class _Phone:
    said: list[str]

    def is_direct(self, external_id: str) -> bool:
        return True

    def capabilities(self) -> ChannelCapabilities:
        return ChannelCapabilities(max_classification="restricted")

    async def say(self, external_id: str, text: str) -> None:
        self.said.append(text)


async def test_the_title_stays_in_oc8(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    phone, pushed = _Phone(), list[dict[str, Any]]()
    phone.said = []

    async def channels(*_a: Any, **_kw: Any) -> dict[str, Any]:
        return {"phone": phone}

    async def links(*_a: Any, member_ids: list[uuid.UUID], **_kw: Any) -> dict[Any, Any]:
        return {i: m.ApprovalChannelBinding(channel="phone", external_id="1") for i in member_ids}

    async def send_one(_sub: Any, payload: dict[str, Any]) -> None:
        pushed.append(payload)

    monkeypatch.setattr("oc8.channels.registry.channels_for_tenant", channels)
    monkeypatch.setattr("oc8.channels.binding.chosen_links", links)
    monkeypatch.setattr(push, "_send_one", send_one)
    for key in ("vapid_public_key", "vapid_private_key"):
        monkeypatch.setattr(get_settings(), key, "x")

    async def told() -> tuple[set[str], set[str]]:
        while service._background_tasks:
            await asyncio.gather(*list(service._background_tasks))
        sent = {one["title"] + one["body"] for one in pushed}, set(phone.said)
        pushed.clear()
        phone.said.clear()
        return sent

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        for seat in (office.admin, office.employee, office.lead):
            db.add(
                m.PushSubscription(
                    tenant_id=tenant,
                    member_id=seat.member_id,
                    endpoint=f"https://push.example.com/{seat.member_id}",
                    p256dh="p",
                    auth="a",
                )
            )
        agent, _ = await _producer_and_board(db, office)
        run, task = await _run(db, office, chat_mode="agent")
        await note_knowledge(db, run, "restricted")
        asked = {"agentId": str(agent.id), "title": OWES, "spec": SPEC}
        proposed = await _call(db, office, run, task, "propose_board", **asked)
        assert not proposed.output.startswith("ERROR"), proposed.output
        await db.refresh(run)
        proposal_id = uuid.UUID(run.context["builder_proposal_id"])
        proposal = await db.get_one(CopilotProposal, proposal_id)
        board_id = await _apply(db, proposal, "admin")
    assert await told() == ({"Neues Dashboard"}, {"Neues Dashboard"})
    async with app_session(tenant) as db:
        await share_board(
            db,
            board=await db.get_one(m.DataBoard, board_id),
            actor_member_id=office.lead.member_id,
            member_id=office.admin.member_id,
        )
    shared = "Dashboard mit dir geteilt"
    assert await told() == ({shared}, {shared})
