"""The flow dry run (`collab.flow_validation.validate_flow_spec`): the same
verdict as publishing, without publishing, and placeholder `new:<key>` agent
refs for agents a Copilot solution has yet to create."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

import pytest

from oc8 import models as m
from oc8.api.v1.flows import _refusal_for
from oc8.auth.principal import Principal
from oc8.collab.flow_validation import FlowIssue, validate_flow_spec
from tests.api.test_flow_agent_stages_api import (
    _ROLES,
    _agent_stage,
    _approval_stage,
    _h,
    _http,
    _spec,
    _World,
    _world,
)
from tests.conftest import AppSessionFactory

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]


def _handoff_stage(stage_id: str, world: _World, type_name: str, **extra: Any) -> dict[str, Any]:
    return {
        "id": stage_id,
        "kind": "handoff",
        "handoff": {"type": type_name, "to_department_id": str(world.department)},
        **extra,
    }


async def _validate(
    app_session: AppSessionFactory,
    world: _World,
    spec: dict[str, Any],
    *,
    subject: str = "root",
    extra_agents: dict[str, uuid.UUID] | None = None,
) -> list[FlowIssue]:
    principal = Principal(subject=subject, tenant_id=world.tenant, role=_ROLES[subject])
    async with app_session(world.tenant) as db:
        member = await db.get(m.OrgMember, world.root if subject == "root" else world.anna)
        return await validate_flow_spec(
            db, spec, principal=principal, member=member, extra_agents=extra_agents
        )


#: Invalid specs, each with the issue code the dry run gives and the status
#: publishing answers.
_INVALID: dict[str, tuple[Callable[[_World], dict[str, Any]], str, int]] = {
    "unknown_agent": (
        lambda w: _spec(w, _agent_stage("rate", uuid.uuid4())),
        "agent_not_startable",
        403,
    ),
    "unreachable_agent": (
        lambda w: _spec(w, _agent_stage("rate", w.private_agent)),
        "agent_not_startable",
        403,
    ),
    "unknown_handoff_type": (
        lambda w: _spec(w, _handoff_stage("send", w, f"nope.{uuid.uuid4().hex[:6]}")),
        "unknown_handoff_type",
        400,
    ),
    "bad_condition": (
        lambda w: _spec(
            w,
            _agent_stage("rate", w.agent),
            _agent_stage("check", w.agent, after="rate.completed", condition="$.budget ~ 5"),
        ),
        "invalid_spec",
        400,
    ),
    "cycle": (
        lambda w: _spec(
            w,
            _agent_stage("a", w.agent, after="b.completed"),
            _agent_stage("b", w.agent, after="a.completed"),
        ),
        "invalid_spec",
        400,
    ),
    "unusable_department": (
        lambda w: _spec(w, _approval_stage("ok", w.personal)),
        "approval_department_unusable",
        400,
    ),
}


@pytest.mark.parametrize("case", sorted(_INVALID))
async def test_dry_run_and_publish_give_the_same_verdict(
    app_session: AppSessionFactory, case: str
) -> None:
    world = await _world(app_session)
    build, code, status = _INVALID[case]
    spec = build(world)
    issues = await _validate(app_session, world, spec)
    assert issues, case
    assert {i.code for i in issues} == {code}
    async with _http() as client:
        refused = await client.post("/api/v1/flows", json={"spec": spec}, headers=_h(world, "root"))
    assert refused.status_code == status, refused.text
    mapped = _refusal_for(issues)
    assert mapped is not None
    assert mapped.status_code == refused.status_code
    assert mapped.detail == refused.json()["detail"]


async def test_a_valid_spec_has_no_issues(app_session: AppSessionFactory) -> None:
    world = await _world(app_session)
    spec = _spec(
        world,
        _agent_stage("rate", world.agent),
        _approval_stage("ok", world.department, after="rate.completed"),
    )
    assert await _validate(app_session, world, spec) == []
    async with _http() as client:
        published = await client.post(
            "/api/v1/flows", json={"spec": spec}, headers=_h(world, "root")
        )
    assert published.status_code == 201, published.text


async def test_declared_new_agent_refs_count_as_reachable(app_session: AppSessionFactory) -> None:
    world = await _world(app_session)
    spec = _spec(
        world,
        _agent_stage("rate", "new:rater"),  # type: ignore[arg-type]
        _agent_stage("check", world.agent, after="rate.completed"),
    )
    spec["stages"].append(
        {
            "id": "each",
            "kind": "for_each",
            "after": "check.completed",
            "for_each": {
                "agent_id": "new:rater",
                "items": "customers",
                "instruction": "Rate {{item}}",
                "result_fields": [{"name": "amount", "type": "number"}],
            },
        }
    )
    issues = await _validate(app_session, world, spec, extra_agents={"rater": world.department})
    assert issues == []


async def test_undeclared_new_agent_ref_is_an_issue(app_session: AppSessionFactory) -> None:
    world = await _world(app_session)
    spec = _spec(world, _agent_stage("rate", "new:ghost"))  # type: ignore[arg-type]
    for extra in (None, {"rater": world.department}):
        issues = await _validate(app_session, world, spec, extra_agents=extra)
        assert [(i.code, i.stage_id) for i in issues] == [("unknown_new_agent", "rate")]
        assert "new:ghost" in issues[0].message


async def test_new_agent_ref_needs_agent_manage_in_its_department(
    app_session: AppSessionFactory,
) -> None:
    world = await _world(app_session)
    spec = _spec(world, _agent_stage("rate", "new:rater"))  # type: ignore[arg-type]
    issues = await _validate(
        app_session, world, spec, subject="anna", extra_agents={"rater": world.department}
    )
    assert [(i.code, i.stage_id, i.ref) for i in issues] == [
        ("agent_not_startable", "rate", "new:rater")
    ]


async def test_parse_issues_never_show_a_placeholder_stand_in(
    app_session: AppSessionFactory,
) -> None:
    world = await _world(app_session)
    stage = _agent_stage("rate", "new:rater")  # type: ignore[arg-type]
    stage["kind"] = "handoff"  # the error echoes the whole stage
    issues = await _validate(
        app_session, world, _spec(world, stage), extra_agents={"rater": world.department}
    )
    assert [i.code for i in issues] == ["invalid_spec"]
    (issue,) = issues
    assert "stage 'rate' is a handoff stage and needs 'handoff'" in issue.message
    # Pydantic echoes (and cuts short) the stage, stand-in included: never shown.
    assert "input_value" not in issue.message


async def test_publish_refuses_new_agent_refs(app_session: AppSessionFactory) -> None:
    world = await _world(app_session)
    spec = _spec(world, _agent_stage("rate", "new:rater"))  # type: ignore[arg-type]
    async with _http() as client:
        refused = await client.post("/api/v1/flows", json={"spec": spec}, headers=_h(world, "root"))
    assert refused.status_code == 400, refused.text
    assert "new:rater" in refused.text
