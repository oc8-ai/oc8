"""What a run shows of its repeats: each stage's round and earlier rounds,
the run's active rules, and a rejection's reason only to readers who may see
the card it was given on."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from oc8 import models as m
from oc8.api.v1.flows import _BatchView, _Decision, _stage_dtos
from oc8.authz.permissions import SEAT_APPROVER
from oc8.authz.scope import subject_uuid_for
from oc8.collab import flow_approval_stage
from oc8.collab.flow_context import HISTORY_KEY, REPEAT_KEY, stage_state
from oc8.collab.flow_spec import parse_flow_spec
from tests.api.test_flow_agent_stages_api import (
    _approval_stage,
    _flow_run,
    _h,
    _http,
    _publish,
    _spec,
    _start,
    _world,
)
from tests.conftest import AppSessionFactory


def _repeat_spec(world: Any) -> dict[str, Any]:
    """draft -> finance, finance sends the run back to draft on a rejection
    (at most twice); `side` runs outside every round set."""
    return _spec(
        world,
        _approval_stage("draft", world.department),
        _approval_stage(
            "finance",
            world.department,
            after="draft.approved",
            repeat={"back_to": "draft", "when": "rejected", "max": 2},
        ),
        _approval_stage("side", world.department),
    )


async def _bert(app_session: AppSessionFactory, world: Any) -> None:
    """Bert approves for the stages' department; Anna holds `flow:view` but
    no seat there and no `approval:view_any`."""
    async with app_session(world.tenant) as db:
        bert = m.OrgMember(
            tenant_id=world.tenant,
            subject="bert",
            subject_uuid=subject_uuid_for("bert"),
            display_name="Bert",
        )
        db.add(bert)
        await db.flush()
        db.add(
            m.OrgMemberDepartment(
                tenant_id=world.tenant,
                member_id=bert.id,
                department_id=world.department,
                seat_role=SEAT_APPROVER,
            )
        )


async def _decide(client: Any, world: Any, card: str, decision: str, reason: str, who: str) -> None:
    got = await client.post(
        f"/api/v1/approvals/{card}/decision",
        json={"decision": decision, "reason": reason},
        headers=_h(world, who),
    )
    assert got.status_code == 200, got.text
    await flow_approval_stage.wait_idle()


@pytest.mark.asyncio
@pytest.mark.usefixtures("redis_url")
async def test_run_dto_shows_rounds_history_and_reason_per_reader(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.api.v1 import flows as flows_api

    world = await _world(app_session)
    await _bert(app_session, world)
    async with _http() as client:
        pub = await _publish(client, world, _repeat_spec(world))
        started = await _start(client, world, pub["id"])
        run = await _flow_run(app_session, world, started.json()["id"])
        draft_card = stage_state(run, "draft")["approval_id"]
        await _decide(client, world, draft_card, "approve", "Looks good", "bert")
        run = await _flow_run(app_session, world, str(run.id))
        finance_card = stage_state(run, "finance")["approval_id"]
        await _decide(client, world, finance_card, "reject", "Too expensive", "bert")
        run = await _flow_run(app_session, world, str(run.id))
        assert stage_state(run, "draft")["round"] == 2

        calls: list[int] = []
        real = flows_api.decided_flow_cards

        async def counted(db: Any, approval_ids: Any, *, actor: Any) -> Any:
            calls.append(len(approval_ids))
            return await real(db, approval_ids, actor=actor)

        monkeypatch.setattr(flows_api, "decided_flow_cards", counted)
        seen: dict[str, dict[str, Any]] = {}
        for subject in ("anna", "bert"):
            got = await client.get(f"/api/v1/flow-runs/{run.id}", headers=_h(world, subject))
            assert got.status_code == 200, got.text
            seen[subject] = got.json()
            listed = await client.get("/api/v1/flow-runs", headers=_h(world, subject))
            assert listed.status_code == 200, listed.text
            (in_list,) = [r for r in listed.json() if r["id"] == str(run.id)]
            assert in_list["stages"] == seen[subject]["stages"]
            assert in_list["rounds"] == seen[subject]["rounds"]
    # One query per request for the cards of every round (draft's two,
    # finance's one, side's), never one per history entry.
    assert calls == [4, 4, 4, 4]

    bert = {s["id"]: s for s in seen["bert"]["stages"]}
    draft, finance, side = bert["draft"], bert["finance"], bert["side"]
    assert (draft["round"], draft["maxRounds"], draft["status"]) == (2, 3, "waiting")
    assert (finance["round"], finance["maxRounds"], finance["status"]) == (2, 3, "pending")
    assert (side["round"], side["maxRounds"], side["history"]) == (1, None, [])
    assert finance["repeat"] == {"backTo": "draft", "when": "rejected", "max": 2}
    assert draft["repeat"] is None and side["repeat"] is None
    assert seen["bert"]["rounds"] == {"finance": {"round": 2, "maxRounds": 3}}
    # The run never shows a reason of its own; the engine's keys stay hidden.
    assert not any(k.startswith("__") for k in seen["bert"]["context"])

    (old_draft,) = draft["history"]
    assert old_draft["round"] == 1
    assert old_draft["status"] == "approved"
    assert old_draft["approvalId"] == draft_card
    assert old_draft["at"]
    assert old_draft["reason"] is None  # it sent nobody back
    assert (old_draft["decision"], old_draft["decidedBy"]) == ("approved", "Bert")
    assert old_draft["decisionNote"] == "Looks good"
    (old_finance,) = finance["history"]
    assert (old_finance["round"], old_finance["status"]) == (1, "rejected")
    assert old_finance["approvalId"] == finance_card
    assert old_finance["reason"] == "Too expensive"
    assert (old_finance["decision"], old_finance["decidedBy"]) == ("rejected", "Bert")
    assert old_finance["decisionNote"] == "Too expensive"

    # Anna may not see the cards: the rounds and statuses, not who or why.
    anna = {s["id"]: s for s in seen["anna"]["stages"]}
    (anna_finance,) = anna["finance"]["history"]
    assert (anna_finance["round"], anna_finance["status"]) == (1, "rejected")
    assert anna_finance["approvalId"] == finance_card
    assert anna_finance["reason"] is None
    assert (anna_finance["decision"], anna_finance["decidedBy"]) == (None, None)
    assert (anna_finance["decidedAt"], anna_finance["decisionNote"]) == (None, None)
    (anna_draft,) = anna["draft"]["history"]
    assert (anna_draft["decidedBy"], anna_draft["decisionNote"]) == (None, None)
    assert seen["anna"]["rounds"] == {"finance": {"round": 2, "maxRounds": 3}}


def _agent_spec() -> dict[str, Any]:
    agent = {
        "agent_id": str(uuid.uuid4()),
        "instruction": "Write",
        "result_fields": [{"name": "text", "type": "string"}],
    }
    return {
        "id": "f",
        "version": "1.0.0",
        "trigger": {"event": "e", "from_department_id": str(uuid.uuid4())},
        "stages": [
            {"id": "write", "kind": "agent", "agent": agent},
            {
                "id": "check",
                "kind": "agent",
                "agent": agent,
                "after": "write.completed",
                "repeat": {"back_to": "write", "when": "failed"},
            },
        ],
    }


def test_an_errors_reason_shows_like_the_error_and_an_unseen_cards_does_not() -> None:
    card = uuid.uuid4()
    run = m.FlowRun(
        context={
            "stages": {"write": {"round": 2}, "check": {"round": 2}},
            REPEAT_KEY: {"check": {"round": 2, "reason": "Too short", "from": "check"}},
            HISTORY_KEY: {
                "check": [
                    {
                        "round": 1,
                        "status": "failed",
                        "error": "Too short",
                        "reason": "Too short",
                        "reason_source": "error",
                        "at": "2026-12-10T10:00:00+00:00",
                    }
                ],
                "write": [
                    {
                        "round": 1,
                        "status": "completed",
                        "result": {"text": "Hi"},
                        "approval_id": str(card),
                        "reason": "secret",
                        "reason_source": "approval",
                        "at": "2026-12-10T10:00:00+00:00",
                    }
                ],
            },
        }
    )
    spec = parse_flow_spec(_agent_spec())
    view = _BatchView(stats={}, openable=frozenset())
    stages = {s.id: s for s in _stage_dtos(run, spec, view, {})}
    (check,) = stages["check"].history
    assert (check.round, check.status, check.error, check.reason) == (
        1,
        "failed",
        "Too short",
        "Too short",
    )
    assert stages["check"].repeat is not None and stages["check"].repeat.max == 3
    assert (stages["check"].round, stages["check"].max_rounds) == (2, 4)
    (write,) = stages["write"].history
    assert write.result == {"text": "Hi"}
    assert write.reason is None  # an approval's reason, its card unseen
    seen: dict[uuid.UUID, _Decision] = {card: ("rejected", None, "secret", "Bert")}
    stages = {s.id: s for s in _stage_dtos(run, spec, view, seen)}
    assert stages["write"].history[0].reason == "secret"


@pytest.mark.asyncio
@pytest.mark.usefixtures("redis_url")
async def test_start_data_cannot_plant_engine_keys_and_publish_refuses_reading_them(
    app_session: AppSessionFactory,
) -> None:
    world = await _world(app_session)
    async with _http() as client:
        spec = _repeat_spec(world)
        spec["stages"][0]["approval"]["detail"] = "Before: {{__repeat.finance.reason}}"
        refused = await client.post("/api/v1/flows", json={"spec": spec}, headers=_h(world, "root"))
        assert refused.status_code == 400, refused.text
        assert "__repeat.finance.reason" in refused.text

        pub = await _publish(client, world, _repeat_spec(world))
        planted = {"finance": {"round": 5, "reason": "planted", "from": "finance"}}
        started = await _start(
            client,
            world,
            pub["id"],
            __repeat=planted,
            __history={"draft": [{"round": 1, "status": "approved"}]},
        )
        assert started.status_code == 201, started.text
        run = await _flow_run(app_session, world, started.json()["id"])
    assert REPEAT_KEY not in run.context
    assert HISTORY_KEY not in run.context
    assert run.context["customer"] == "ACME"


@pytest.mark.asyncio
@pytest.mark.usefixtures("redis_url")
async def test_a_pending_card_opens_only_for_readers_who_may_see_it(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.api.v1 import flows as flows_api

    world = await _world(app_session)
    await _bert(app_session, world)
    calls: list[int] = []
    real = flows_api.visible_flow_cards

    async def counted(db: Any, approval_ids: Any, *, actor: Any) -> Any:
        calls.append(len(approval_ids))
        return await real(db, approval_ids, actor=actor)

    monkeypatch.setattr(flows_api, "visible_flow_cards", counted)
    async with _http() as client:
        pub = await _publish(client, world, _repeat_spec(world))
        started = await _start(client, world, pub["id"])
        run_id = started.json()["id"]
        calls.clear()  # the start's own answer is a run view as well
        seen: dict[str, dict[str, Any]] = {}
        for subject in ("anna", "bert"):
            got = await client.get(f"/api/v1/flow-runs/{run_id}", headers=_h(world, subject))
            assert got.status_code == 200, got.text
            seen[subject] = {s["id"]: s for s in got.json()["stages"]}
            listed = await client.get("/api/v1/flow-runs", headers=_h(world, subject))
            (in_list,) = [r for r in listed.json() if r["id"] == run_id]
            assert {s["id"]: s for s in in_list["stages"]} == seen[subject]
    # One query per request for every pending card (draft's and side's).
    assert calls == [2, 2, 2, 2]
    assert seen["bert"]["draft"]["status"] == "waiting"
    assert seen["bert"]["draft"]["canOpenCard"] is True
    assert seen["anna"]["draft"]["canOpenCard"] is False
    # Only a waiting approval stage says whether its card opens.
    assert seen["bert"]["finance"]["canOpenCard"] is None
