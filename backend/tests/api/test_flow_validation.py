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


async def test_a_new_agent_in_a_new_department_needs_department_manage(
    app_session: AppSessionFactory,
) -> None:
    """A placeholder whose department the solution creates (`newdept:<key>`):
    only who may create departments and agents outside any seat reaches it."""
    world = await _world(app_session)
    spec = _spec(world, _agent_stage("rate", "new:rater"))  # type: ignore[arg-type]
    extra: dict[str, uuid.UUID | str] = {"rater": "newdept:ops"}
    assert await _validate(app_session, world, spec, extra_agents=extra) == []
    issues = await _validate(app_session, world, spec, subject="anna", extra_agents=extra)
    assert [(i.code, i.stage_id, i.ref) for i in issues] == [
        ("agent_not_startable", "rate", "new:rater")
    ]


async def test_a_malformed_placeholder_department_is_an_issue(
    app_session: AppSessionFactory,
) -> None:
    world = await _world(app_session)
    spec = _spec(world, _agent_stage("rate", "new:rater"))  # type: ignore[arg-type]
    issues = await _validate(app_session, world, spec, extra_agents={"rater": "ops"})
    assert [(i.code, i.ref) for i in issues] == [("agent_not_startable", "new:rater")]


@pytest.mark.parametrize("where", ["missing", "archived", "personal"])
async def test_a_placeholder_in_an_unusable_department_is_an_issue(
    app_session: AppSessionFactory, where: str
) -> None:
    """The department a new agent goes into is checked like an approval
    stage's: it exists in the tenant, is live, and is nobody's personal one."""
    world = await _world(app_session)
    department: uuid.UUID
    if where == "missing":
        department = uuid.uuid4()
    elif where == "personal":
        department = world.personal
    else:
        async with app_session(world.tenant) as db:
            gone = m.Department(tenant_id=world.tenant, name="Alt", frame={"tools": {}})
            db.add(gone)
            await db.flush()
            from sqlalchemy import func

            gone.deleted_at = func.now()
            await db.flush()
            department = gone.id
    spec = _spec(world, _agent_stage("rate", "new:rater"))  # type: ignore[arg-type]
    issues = await _validate(app_session, world, spec, extra_agents={"rater": department})
    assert [(i.code, i.stage_id, i.ref) for i in issues] == [
        ("agent_not_startable", "rate", "new:rater")
    ]


async def test_no_stand_in_ever_reaches_an_issue(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every stand-in the dry run mints stays inside it: no issue field holds
    one, and a placeholder's issue names it by `new:<key>`."""
    from oc8.collab import flow_validation

    minted: list[uuid.UUID] = []
    real = uuid.uuid4

    def recording() -> uuid.UUID:
        value = real()
        minted.append(value)
        return value

    world = await _world(app_session)
    monkeypatch.setattr(flow_validation.uuid, "uuid4", recording)
    broken = _agent_stage("rate", "new:rater")  # type: ignore[arg-type]
    broken["kind"] = "handoff"
    cases = [
        (_spec(world, broken), "operator"),
        (_spec(world, _agent_stage("rate", "new:rater")), "anna"),  # type: ignore[arg-type]
        (
            _spec(
                world,
                _agent_stage("rate", "new:rater"),  # type: ignore[arg-type]
                _agent_stage("again", "new:rater", after="rate.completed"),  # type: ignore[arg-type]
                _agent_stage("gone", "new:ghost", after="again.completed"),  # type: ignore[arg-type]
            ),
            "anna",
        ),
    ]
    seen: list[FlowIssue] = []
    for spec, who in cases:
        issues = await _validate(
            app_session,
            world,
            spec,
            subject="anna" if who == "anna" else "root",
            extra_agents={"rater": world.department},
        )
        assert issues
        seen += issues
    assert minted, "the dry run minted no stand-in: the test proves nothing"
    text = repr(seen)
    for stand_in in minted:
        assert str(stand_in) not in text
        assert stand_in.hex not in text
    refs = {i.ref for i in seen if i.code == "agent_not_startable"}
    assert refs == {"new:rater"}
    assert any(i.ref == "new:ghost" for i in seen)
