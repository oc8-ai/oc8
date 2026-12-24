"""Rule suggestions over HTTP (`api/v1/rule_suggestions.py`): only whoever
may edit the agent sees, accepts or declines one; approvers are named as
ruling G6 allows; the approvals inbox carries the suggestion a card reached
for editors only."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from oc8 import models as m
from oc8.approvals import decide_approval
from oc8.auth import get_identity_provider
from oc8.authz.scope import subject_uuid_for
from oc8.departments.repo import departments_of_members
from oc8.guardrails import learned_rule
from oc8.guardrails.validate import RuleRefused
from oc8.learning import rule_suggestions
from oc8.main import create_app
from oc8.notifications import delivery, service
from tests.conftest import AppSessionFactory
from tests.learning.helpers import Jobs
from tests.learning.rule_fixtures import (
    MAIL,
    Office,
    actor,
    configure,
    held_card,
    held_run,
    mail_capa,
    office,
    to_domains,
    warm_listing,
)

pytestmark = pytest.mark.asyncio

#: A card compared on nothing: its decisions can only make "always".
NO_VALUE: dict[str, Any] = {}


@pytest.fixture(autouse=True)
def _jobs(monkeypatch: pytest.MonkeyPatch) -> Iterator[Jobs]:
    jobs = Jobs()
    monkeypatch.setattr("oc8.learning.background._spawn", jobs)
    monkeypatch.setattr("oc8.learning.reflect.schedule_reflection", lambda **_: None)
    monkeypatch.setattr("oc8.learning.reflect.schedule_success_check", lambda **_: None)
    yield jobs


@pytest.fixture(autouse=True)
async def _delivered(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    async def _fake(**_: Any) -> None:
        return None

    monkeypatch.setattr(delivery, "deliver", _fake)
    yield
    while service._background_tasks:
        await asyncio.gather(*list(service._background_tasks), return_exceptions=True)


@pytest.fixture(autouse=True)
def _events(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    sent: list[tuple[str, dict[str, Any]]] = []

    class _Bus:
        async def publish_event(
            self, _tenant: Any, event: str, data: dict[str, Any], **__: Any
        ) -> None:
            sent.append((event, data))

    monkeypatch.setattr(rule_suggestions, "get_event_bus", lambda: _Bus())
    return sent


def _h(tenant: uuid.UUID, subject: str, role: str) -> dict[str, str]:
    token = get_identity_provider().mint(tenant_id=tenant, subject=subject, role=role)
    return {"Authorization": f"Bearer {token}"}


@asynccontextmanager
async def _http() -> AsyncIterator[AsyncClient]:
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            yield c


async def _office(app_session: AppSessionFactory) -> Office:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        return await office(db, tenant)


async def _approve(
    app_session: AppSessionFactory, o: Office, jobs: Jobs, n: int = 1, **card: Any
) -> list[uuid.UUID]:
    cards: list[uuid.UUID] = []
    async with app_session(o.tenant) as db:
        for _ in range(n):
            row = await held_card(db, o, await held_run(db, o), **card)
            await decide_approval(
                db, row, decision="approve", tenant_id=o.tenant, actor=await actor(db, o)
            )
            cards.append(row.id)
    await jobs.run_all()
    return cards


async def _open_one(app_session: AppSessionFactory, o: Office) -> m.RuleSuggestion:
    async with app_session(o.tenant) as db:
        [row] = (
            (await db.execute(select(m.RuleSuggestion).where(m.RuleSuggestion.state == "open")))
            .scalars()
            .all()
        )
        return row


async def _row(app_session: AppSessionFactory, o: Office, sid: uuid.UUID) -> m.RuleSuggestion:
    async with app_session(o.tenant) as db:
        row = await db.get(m.RuleSuggestion, sid)
        assert row is not None
        return row


async def _member(
    app_session: AppSessionFactory,
    o: Office,
    subject: str,
    *,
    name: str = "",
    seat: tuple[uuid.UUID, str, bool] | None = None,
) -> uuid.UUID:
    """A member, optionally with a seat (department, seat role, agent_manage)."""
    async with app_session(o.tenant) as db:
        member = m.OrgMember(
            tenant_id=o.tenant,
            subject=subject,
            subject_uuid=subject_uuid_for(subject),
            display_name=name,
        )
        db.add(member)
        await db.flush()
        if seat is not None:
            dept, role, manage = seat
            db.add(
                m.OrgMemberDepartment(
                    tenant_id=o.tenant,
                    member_id=member.id,
                    department_id=dept,
                    seat_role=role,
                    agent_manage=manage,
                )
            )
            await db.flush()
        return member.id


async def _other_department(app_session: AppSessionFactory, o: Office) -> uuid.UUID:
    async with app_session(o.tenant) as db:
        dept = m.Department(tenant_id=o.tenant, name="Vertrieb", frame={})
        db.add(dept)
        await db.flush()
        return dept.id


async def _approvers(app_session: AppSessionFactory, o: Office, approvers: dict[str, int]) -> None:
    """Rewrite who approved the open suggestion (member id -> count)."""
    async with app_session(o.tenant) as db:
        row = (
            await db.execute(select(m.RuleSuggestion).where(m.RuleSuggestion.state == "open"))
        ).scalar_one()
        row.evidence = {**row.evidence, "approvers": approvers}


def _url(o: Office, rest: str = "") -> str:
    return f"/api/v1/agents/{o.agent.id}/rule-suggestions{rest}"


def _editor(o: Office) -> dict[str, str]:
    """The office's editor ("ed") as an org admin: may edit and publish."""
    return _h(o.tenant, "ed", "org_admin")


async def _learning_off(app_session: AppSessionFactory, o: Office) -> None:
    async with app_session(o.tenant) as db:
        agent = await db.get(m.Agent, o.agent.id)
        assert agent is not None
        agent.learn_from_outcomes = False


# -- list -----------------------------------------------------------------------------


async def test_editor_lists_open_suggestions(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    row = await _open_one(app_session, o)
    async with _http() as c:
        r = await c.get(_url(o), headers=_editor(o))
    assert r.status_code == 200, r.text
    [item] = r.json()
    assert item["id"] == str(row.id) and item["agentId"] == str(o.agent.id)
    assert item["pattern"] == "always" and item["change"] == "new_rule"
    assert item["approved"] == 5 and item["rejected"] == 0
    assert item["connection"] == "email" and item["tool"] == "mail_draft"
    assert item["toolLabel"] and item["connectionLabel"]
    assert item["tier"] == "write" and item["state"] == "open"
    assert item["bound"] is None and item["ruleId"] is None and item["published"] is None
    # The approver has no name to show: summed up, and never by id.
    assert item["approvers"] == [] and item["others"] == 5
    assert str(o.approver) not in str(item)


async def test_an_up_to_suggestion_carries_its_bound_and_field(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 3)
    async with _http() as c:
        r = await c.get(_url(o), headers=_editor(o))
    assert r.status_code == 200, r.text
    [item] = r.json()
    assert item["pattern"] == "up_to" and item["bound"] == 1900
    assert item["valueKind"] == "eur" and item["highestApproved"] == 1940
    assert item["lowestRejected"] is None and item["oldBound"] is None


async def test_non_editor_gets_404(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    row = await _open_one(app_session, o)
    # A seat in the department that may not edit its agents.
    await _member(app_session, o, "viewer", seat=(o.dept, "dept_viewer", False))
    # Someone who may edit agents, but in another department only.
    other = await _other_department(app_session, o)
    await _member(app_session, o, "elsewhere", seat=(other, "dept_viewer", True))
    routes = (
        ("GET", _url(o)),
        ("POST", _url(o, f"/{row.id}/accept")),
        ("POST", _url(o, f"/{row.id}/decline")),
    )
    async with _http() as c:
        # May edit no agent anywhere: refused at the door.
        for subject in ("viewer", "ap"):
            for method, path in routes:
                r = await c.request(method, path, headers=_h(o.tenant, subject, "member"), json={})
                assert r.status_code == 403, (subject, method, path, r.text)
        # May edit agents, not this one: as if it did not exist.
        for method, path in routes:
            r = await c.request(method, path, headers=_h(o.tenant, "elsewhere", "member"), json={})
            assert r.status_code == 404, (method, path, r.text)
    assert (await _row(app_session, o, row.id)).state == "open"


async def test_learning_off_lists_nothing(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o = await _office(app_session)
    cards = await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    row = await _open_one(app_session, o)
    await _learning_off(app_session, o)
    async with _http() as c:
        r = await c.get(_url(o), headers=_editor(o))
        assert r.status_code == 200 and r.json() == []
        r = await c.get("/api/v1/approvals?status=approved", headers=_editor(o))
        assert r.status_code == 200
        assert [a["ruleSuggestion"] for a in r.json() if a["id"] == str(cards[-1])] == [None]
        for verb in ("accept", "decline"):
            r = await c.post(_url(o, f"/{row.id}/{verb}"), headers=_editor(o), json={})
            assert r.status_code == 409, r.text
            assert r.json()["detail"] == {"code": "learning_off"}
        # The row's own checks come first: an unknown id is `not_open`.
        for verb in ("accept", "decline"):
            r = await c.post(_url(o, f"/{uuid.uuid4()}/{verb}"), headers=_editor(o), json={})
            assert r.status_code == 409, r.text
            assert r.json()["detail"] == {"code": "not_open"}
    # Hidden, not superseded: switching learning back on restores it.
    assert (await _row(app_session, o, row.id)).state == "open"


# -- approver names (ruling G6) -----------------------------------------------------------


async def _personal_agent(app_session: AppSessionFactory, o: Office, owner: uuid.UUID) -> None:
    """Move the office's agent into `owner`'s personal department: their seat
    there is no seat in a team (`member_departments`), so it names nobody."""
    async with app_session(o.tenant) as db:
        personal = m.Department(
            tenant_id=o.tenant,
            name="Meine",
            kind="personal",
            owner_member_id=owner,
            frame={"closed": "true", "tools": {"email": MAIL}},
        )
        db.add(personal)
        await db.flush()
        db.add(
            m.OrgMemberDepartment(
                tenant_id=o.tenant,
                member_id=owner,
                department_id=personal.id,
                seat_role="dept_viewer",
                agent_manage=True,
            )
        )
        agent = await db.get(m.Agent, o.agent.id)
        assert agent is not None
        agent.department_id = personal.id


async def test_approver_names_only_for_members_the_viewer_may_see(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    # Anna holds no seat in the agent's department (nor does anyone: it is
    # the viewer's personal one).
    anna = await _member(app_session, o, "anna", name="Anna")
    viewer = await _member(app_session, o, "vw", name="Vera")
    await _personal_agent(app_session, o, viewer)
    await _approvers(app_session, o, {str(anna): 3, str(viewer): 1})
    async with _http() as c:
        # A member token: no `member:view`.
        r = await c.get(_url(o), headers=_h(o.tenant, "vw", "member"))
        assert r.status_code == 200, r.text
        [hidden] = r.json()
        # The same person as an org admin: `member:view` tenant-wide.
        r = await c.get(_url(o), headers=_h(o.tenant, "vw", "org_admin"))
        assert r.status_code == 200, r.text
        [named] = r.json()
    assert hidden["approvers"] == [{"name": None, "you": True, "count": 1}]
    assert hidden["others"] == 3
    assert "Anna" not in str(hidden)
    assert named["approvers"] == [
        {"name": "Anna", "you": False, "count": 3},
        {"name": "Vera", "you": True, "count": 1},
    ]
    assert named["others"] == 0
    for item in (hidden, named):
        assert str(anna) not in str(item) and str(viewer) not in str(item)


async def test_approver_names_of_the_agents_department_are_shown(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    other = await _other_department(app_session, o)
    anna = await _member(app_session, o, "anna", name="Anna", seat=(o.dept, "dept_approver", False))
    bob = await _member(app_session, o, "bob", name="Bob", seat=(other, "dept_approver", False))
    viewer = await _member(app_session, o, "vw", name="Vera", seat=(o.dept, "dept_viewer", True))
    await _approvers(app_session, o, {str(anna): 3, str(bob): 2})
    async with _http() as c:
        r = await c.get(_url(o), headers=_h(o.tenant, "vw", "member"))
    assert r.status_code == 200, r.text
    [item] = r.json()
    assert item["approvers"] == [{"name": "Anna", "you": False, "count": 3}]
    assert item["others"] == 2
    assert "Bob" not in str(item) and str(bob) not in str(item) and str(viewer) not in str(item)


# -- accept and decline ---------------------------------------------------------------------


async def test_accept_route_publishes_and_returns_the_rule(
    app_session: AppSessionFactory,
    redis_url: str,
    _jobs: Jobs,
    _events: list[tuple[str, dict[str, Any]]],
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    row = await _open_one(app_session, o)
    _events.clear()
    async with _http() as c:
        r = await c.post(_url(o, f"/{row.id}/accept"), headers=_editor(o), json={})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["state"] == "accepted" and body["published"] is True
        assert body["ruleId"].startswith("learned-")
        assert (await c.get(_url(o), headers=_editor(o))).json() == []
    assert (rule_suggestions.EVENT, {"agent_id": str(o.agent.id)}) in _events


async def test_accept_without_the_right_to_publish_waits(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    row = await _open_one(app_session, o)
    # Edits the department's agents (agent_manage), may not publish them.
    await _member(app_session, o, "vw", seat=(o.dept, "dept_viewer", True))
    async with _http() as c:
        r = await c.post(
            _url(o, f"/{row.id}/accept"), headers=_h(o.tenant, "vw", "member"), json={}
        )
    assert r.status_code == 200, r.text
    assert r.json()["state"] == "accepted" and r.json()["published"] is False


async def test_accept_with_a_bound(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 3)
    row = await _open_one(app_session, o)
    async with _http() as c:
        for bad in (0, -5, 1e28, "x"):
            r = await c.post(_url(o, f"/{row.id}/accept"), headers=_editor(o), json={"bound": bad})
            assert r.status_code == 422, (bad, r.text)
        r = await c.post(_url(o, f"/{row.id}/accept"), headers=_editor(o), json={"bound": 2500})
    assert r.status_code == 200, r.text
    assert r.json()["state"] == "accepted"


#: 20 integer digits: past 2**53, where a float loses digits.
_BIG = 12345678901234567891


async def test_a_large_bound_stays_exact(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 3)
    row = await _open_one(app_session, o)
    async with app_session(o.tenant) as db:
        stored = await db.get(m.RuleSuggestion, row.id)
        assert stored is not None
        stored.bound = Decimal(_BIG)
    async with _http() as c:
        r = await c.get(_url(o), headers=_editor(o))
        assert r.status_code == 200, r.text
        # A JSON number, not a string, and every digit of it.
        assert f'"bound":{_BIG}' in r.text
        assert r.json()[0]["bound"] == _BIG
        for bad in (10**28, 10**28 + 1):
            r = await c.post(_url(o, f"/{row.id}/accept"), headers=_editor(o), json={"bound": bad})
            assert r.status_code == 422, (bad, r.text)
        r = await c.post(_url(o, f"/{row.id}/accept"), headers=_editor(o), json={"bound": _BIG + 1})
    assert r.status_code == 200, r.text
    async with app_session(o.tenant) as db:
        agent = await db.get(m.Agent, o.agent.id)
        assert agent is not None
        [rule] = agent.guardrails["rules"]
        assert rule["conditions"][0]["value"] == _BIG + 1


async def test_approver_memberships_are_read_once_per_request(
    app_session: AppSessionFactory,
    redis_url: str,
    _jobs: Jobs,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No lookup per approver and suggestion: one batched read per request."""
    warm_listing(monkeypatch, "mail_draft", "mail_send")
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    await _approve(app_session, o, _jobs, 5, tool="mail_send", tier="outward", compared=NO_VALUE)
    anna = await _member(app_session, o, "anna", name="Anna", seat=(o.dept, "dept_approver", False))
    bob = await _member(app_session, o, "bob", name="Bob")
    async with app_session(o.tenant) as db:
        for row in (
            await db.execute(select(m.RuleSuggestion).where(m.RuleSuggestion.state == "open"))
        ).scalars():
            row.evidence = {**row.evidence, "approvers": {str(anna): 3, str(bob): 2}}
        await held_card(db, o, await held_run(db, o), compared=NO_VALUE)
        await held_card(db, o, await held_run(db, o), tool="mail_send", tier="outward")
    calls: list[int] = []
    real = departments_of_members

    async def _spy(db: Any, **kwargs: Any) -> Any:
        calls.append(len(kwargs["member_ids"]))
        return await real(db, **kwargs)

    async def _never(*_: Any, **__: Any) -> Any:
        raise AssertionError("one member at a time")

    monkeypatch.setattr("oc8.api.v1.rule_suggestions.departments_of_members", _spy)
    monkeypatch.setattr("oc8.departments.repo.member_departments", _never)
    async with _http() as c:
        member_token = _h(o.tenant, "vw", "member")
        await _member(app_session, o, "vw", seat=(o.dept, "dept_viewer", True))
        r = await c.get(_url(o), headers=member_token)
        assert r.status_code == 200, r.text
        assert len(r.json()) == 2
        for item in r.json():
            assert item["approvers"] == [{"name": "Anna", "you": False, "count": 3}]
            assert item["others"] == 2
        assert calls == [2]
        calls.clear()
        r = await c.get("/api/v1/approvals", headers=member_token)
        assert r.status_code == 200, r.text
        assert len([a for a in r.json() if a["ruleSuggestion"]]) == 2
        assert calls == [2]


async def test_a_bound_on_always_is_422(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    row = await _open_one(app_session, o)
    async with _http() as c:
        r = await c.post(_url(o, f"/{row.id}/accept"), headers=_editor(o), json={"bound": 10})
    assert r.status_code == 422 and r.json()["detail"] == {"code": "bound_not_allowed"}


async def test_accept_outward_without_the_tick_is_422(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    warm_listing(monkeypatch, "mail_send")
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, tool="mail_send", tier="outward", compared=NO_VALUE)
    row = await _open_one(app_session, o)
    async with _http() as c:
        r = await c.post(_url(o, f"/{row.id}/accept"), headers=_editor(o), json={})
        assert r.status_code == 422, r.text
        assert r.json()["detail"] == {"code": "outward_not_acknowledged"}
        r = await c.post(
            _url(o, f"/{row.id}/accept"),
            headers=_editor(o),
            json={"acknowledgeOutward": True},
        )
    assert r.status_code == 200, r.text
    assert r.json()["tier"] == "outward" and r.json()["state"] == "accepted"


async def test_accept_twice_is_409_not_open(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    row = await _open_one(app_session, o)
    async with _http() as c:
        r = await c.post(_url(o, f"/{row.id}/accept"), headers=_editor(o), json={})
        assert r.status_code == 200, r.text
        r = await c.post(_url(o, f"/{row.id}/accept"), headers=_editor(o), json={})
        assert r.status_code == 409 and r.json()["detail"] == {"code": "not_open"}
        r = await c.post(_url(o, f"/{uuid.uuid4()}/decline"), headers=_editor(o), json={})
        assert r.status_code == 409 and r.json()["detail"] == {"code": "not_open"}


async def test_a_stale_accept_is_409_and_the_suggestion_stays_superseded(
    app_session: AppSessionFactory,
    redis_url: str,
    _jobs: Jobs,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    row = await _open_one(app_session, o)

    async def _deletes(*_: Any, **__: Any) -> str:
        return "deletes"

    monkeypatch.setattr(learned_rule, "tool_harm", _deletes)
    async with _http() as c:
        r = await c.post(_url(o, f"/{row.id}/accept"), headers=_editor(o), json={})
    assert r.status_code == 409 and r.json()["detail"] == {"code": "stale"}
    assert (await _row(app_session, o, row.id)).state == "superseded"


async def test_a_refused_rule_set_maps_through_refuse_rule(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    row = await _open_one(app_session, o)

    async def _refuse(*_: Any, **__: Any) -> None:
        raise RuleRefused("admin_rule_locked", 0, "r1")

    monkeypatch.setattr("oc8.guardrails.validate.validate_for_agent", _refuse)
    async with _http() as c:
        r = await c.post(_url(o, f"/{row.id}/accept"), headers=_editor(o), json={})
    assert r.status_code == 422, r.text
    assert r.json()["detail"] == {"error": "admin_rule_locked", "index": 0, "detail": "r1"}
    assert (await _row(app_session, o, row.id)).state == "open"


async def test_decline_route(
    app_session: AppSessionFactory,
    redis_url: str,
    _jobs: Jobs,
    _events: list[tuple[str, dict[str, Any]]],
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    row = await _open_one(app_session, o)
    _events.clear()
    async with _http() as c:
        r = await c.post(_url(o, f"/{row.id}/decline"), headers=_editor(o), json={})
        assert r.status_code == 200, r.text
        assert r.json()["state"] == "declined" and r.json()["published"] is None
        assert (await c.get(_url(o), headers=_editor(o))).json() == []
    assert _events == [(rule_suggestions.EVENT, {"agent_id": str(o.agent.id)})]


# -- the approvals inbox ----------------------------------------------------------------------


async def test_the_approvals_list_carries_the_suggestion_for_editors_only(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    row = await _open_one(app_session, o)
    async with app_session(o.tenant) as db:
        card = await held_card(db, o, await held_run(db, o), compared=NO_VALUE)
        other = await held_card(db, o, await held_run(db, o), tool="mail_send", tier="outward")
    async with _http() as c:
        r = await c.get("/api/v1/approvals", headers=_editor(o))
        assert r.status_code == 200, r.text
        by_id = {a["id"]: a for a in r.json()}
        assert by_id[str(card.id)]["ruleSuggestion"]["id"] == str(row.id)
        assert by_id[str(other.id)]["ruleSuggestion"] is None
        # The approver may decide the card, not edit the agent: no suggestion.
        r = await c.get("/api/v1/approvals", headers=_h(o.tenant, "ap", "member"))
        assert r.status_code == 200, r.text
        by_id = {a["id"]: a for a in r.json()}
        assert by_id[str(card.id)]["ruleSuggestion"] is None


async def test_a_decided_card_carries_the_suggestion_it_reached(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o = await _office(app_session)
    cards = await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    row = await _open_one(app_session, o)
    async with _http() as c:
        r = await c.get("/api/v1/approvals?status=approved", headers=_editor(o))
    assert r.status_code == 200, r.text
    by_id = {a["id"]: a for a in r.json()}
    assert by_id[str(cards[-1])]["ruleSuggestion"]["id"] == str(row.id)
    assert by_id[str(cards[-1])]["ruleSuggestion"]["approved"] == 5


# -- pattern 3: a domains suggestion -------------------------------------------------


async def _open_domains(
    app_session: AppSessionFactory,
    jobs: Jobs,
    monkeypatch: pytest.MonkeyPatch,
    *,
    tool: str = "mail_draft",
    tier: str = "write",
    irreversible: bool = False,
) -> tuple[Office, m.RuleSuggestion]:
    """A domains suggestion for kunde.de (5 approvals) and partner.de (6):
    on `mail_draft` (write), or on `mail_send` (outward), sending
    irreversibly if told."""
    warm_listing(monkeypatch, tool)
    o = await _office(app_session)
    await mail_capa(app_session, o, monkeypatch)
    if irreversible:
        await configure(app_session, o, irreversible_tools=[tool])
    await _approve(
        app_session, o, jobs, 3, tool=tool, tier=tier, **to_domains("kunde.de", "partner.de")
    )
    await _approve(app_session, o, jobs, 3, tool=tool, tier=tier, **to_domains("partner.de"))
    await _approve(app_session, o, jobs, 2, tool=tool, tier=tier, **to_domains("kunde.de"))
    row = await _open_one(app_session, o)
    assert row.pattern == "domains"
    return o, row


async def test_a_domains_suggestion_is_listed_with_its_domains(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    o, row = await _open_domains(app_session, _jobs, monkeypatch)
    async with _http() as c:
        r = await c.get(_url(o), headers=_editor(o))
    assert r.status_code == 200, r.text
    [item] = r.json()
    assert item["id"] == str(row.id) and item["pattern"] == "domains"
    assert item["domains"] == ["kunde.de", "partner.de"]
    assert item["acceptedDomains"] == []
    assert item["domainCounts"] == [
        {"domain": "kunde.de", "approved": 5},
        {"domain": "partner.de", "approved": 6},
    ]
    assert item["approved"] == 8 and item["rejected"] == 0
    assert item["bound"] is None and item["irreversibleSend"] is False
    # D1: domains and counts only, never an address or an approver id.
    assert "@" not in str(item) and str(o.approver) not in str(item)


async def test_accept_with_fewer_domains(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    o, row = await _open_domains(app_session, _jobs, monkeypatch, tool="mail_send", tier="outward")
    async with _http() as c:
        r = await c.post(
            _url(o, f"/{row.id}/accept"),
            headers=_editor(o),
            json={"domains": ["partner.de"], "acknowledgeOutward": True},
        )
    assert r.status_code == 200, r.text
    assert r.json()["state"] == "accepted" and r.json()["published"] is True
    async with app_session(o.tenant) as db:
        agent = await db.get(m.Agent, o.agent.id)
        assert agent is not None
        [rule] = agent.guardrails["rules"]
    assert rule["id"] == r.json()["ruleId"]
    assert [c["value"] for c in rule["conditions"]] == [["partner.de"]]
    assert rule.get("risk_acknowledged", False) is False
    assert (await _row(app_session, o, row.id)).proposal["removed"] == ["kunde.de"]


async def test_accept_with_a_new_domain_is_422(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    o, row = await _open_domains(app_session, _jobs, monkeypatch)
    async with _http() as c:
        for domains in (["evil.de"], ["partner.de", "evil.de"]):
            r = await c.post(
                _url(o, f"/{row.id}/accept"), headers=_editor(o), json={"domains": domains}
            )
            assert r.status_code == 422, (domains, r.text)
            assert r.json()["detail"] == {"code": "domains_invalid"}
    assert (await _row(app_session, o, row.id)).state == "open"


async def test_the_domains_request_is_strict(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    o, row = await _open_domains(app_session, _jobs, monkeypatch)
    too_many = [f"d{i}.de" for i in range(51)]
    async with _http() as c:
        for bad in ([], "partner.de", [1], [None], too_many):
            r = await c.post(
                _url(o, f"/{row.id}/accept"), headers=_editor(o), json={"domains": bad}
            )
            assert r.status_code == 422, (bad, r.text)
            # Refused by the schema, never reaching the accept.
            assert not isinstance(r.json()["detail"], dict), (bad, r.text)
        r = await c.post(
            _url(o, f"/{row.id}/accept"),
            headers=_editor(o),
            json={"acknowledgeIrreversible": "yes please"},
        )
        assert r.status_code == 422, r.text
    assert (await _row(app_session, o, row.id)).state == "open"


async def test_domains_on_an_always_suggestion_is_422(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs
) -> None:
    o = await _office(app_session)
    await _approve(app_session, o, _jobs, 5, compared=NO_VALUE)
    row = await _open_one(app_session, o)
    async with _http() as c:
        r = await c.post(
            _url(o, f"/{row.id}/accept"), headers=_editor(o), json={"domains": ["partner.de"]}
        )
    assert r.status_code == 422 and r.json()["detail"] == {"code": "domains_not_allowed"}


async def test_an_irreversible_send_suggestion_says_so(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    o, row = await _open_domains(
        app_session, _jobs, monkeypatch, tool="mail_send", tier="outward", irreversible=True
    )
    async with app_session(o.tenant) as db:
        card = await held_card(
            db,
            o,
            await held_run(db, o),
            tool="mail_send",
            tier="outward",
            **to_domains("partner.de"),
        )
    async with _http() as c:
        r = await c.get(_url(o), headers=_editor(o))
        assert r.status_code == 200, r.text
        [item] = r.json()
        assert item["irreversibleSend"] is True and item["tier"] == "outward"
        r = await c.get("/api/v1/approvals", headers=_editor(o))
    assert r.status_code == 200, r.text
    by_id = {a["id"]: a for a in r.json()}
    offered = by_id[str(card.id)]["ruleSuggestion"]
    assert offered["id"] == str(row.id) and offered["irreversibleSend"] is True


async def test_an_irreversible_send_accept_without_the_flag_is_422(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    o, row = await _open_domains(
        app_session, _jobs, monkeypatch, tool="mail_send", tier="outward", irreversible=True
    )
    async with _http() as c:
        for body in ({}, {"acknowledgeOutward": True}):
            r = await c.post(_url(o, f"/{row.id}/accept"), headers=_editor(o), json=body)
            assert r.status_code == 422, (body, r.text)
            assert r.json()["detail"] == {"code": "irreversible_not_acknowledged"}
        assert (await _row(app_session, o, row.id)).state == "open"
        r = await c.post(
            _url(o, f"/{row.id}/accept"),
            headers=_editor(o),
            json={"acknowledgeIrreversible": True},
        )
    assert r.status_code == 200, r.text
    assert r.json()["state"] == "accepted" and r.json()["irreversibleSend"] is True
    async with app_session(o.tenant) as db:
        agent = await db.get(m.Agent, o.agent.id)
        assert agent is not None
        [rule] = agent.guardrails["rules"]
    assert rule["risk_acknowledged"] is True


async def test_a_non_editor_sees_no_domains_suggestion(
    app_session: AppSessionFactory, redis_url: str, _jobs: Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    o, row = await _open_domains(app_session, _jobs, monkeypatch)
    async with app_session(o.tenant) as db:
        card = await held_card(db, o, await held_run(db, o), **to_domains("partner.de"))
    other = await _other_department(app_session, o)
    await _member(app_session, o, "elsewhere", seat=(other, "dept_viewer", True))
    accept = {"domains": ["partner.de"], "acknowledgeOutward": True}
    async with _http() as c:
        for method, path, body in (
            ("GET", _url(o), None),
            ("POST", _url(o, f"/{row.id}/accept"), accept),
            ("POST", _url(o, f"/{row.id}/decline"), {}),
        ):
            r = await c.request(
                method, path, headers=_h(o.tenant, "elsewhere", "member"), json=body
            )
            assert r.status_code == 404, (method, path, r.text)
        # The approver may decide the card, not edit the agent: no suggestion.
        r = await c.get("/api/v1/approvals", headers=_h(o.tenant, "ap", "member"))
    assert r.status_code == 200, r.text
    by_id = {a["id"]: a for a in r.json()}
    assert by_id[str(card.id)]["ruleSuggestion"] is None
    assert (await _row(app_session, o, row.id)).state == "open"


async def _approve_reading(
    app_session: AppSessionFactory, o: Office, jobs: Jobs, *entries: str, **card: Any
) -> uuid.UUID:
    """One approved call of a run that had read `entries`."""
    async with app_session(o.tenant) as db:
        run = await held_run(db, o, context={"task": "Angebot", "data_areas": list(entries)})
        row = await held_card(db, o, run, **card)
        await decide_approval(
            db, row, decision="approve", tenant_id=o.tenant, actor=await actor(db, o)
        )
        card_id = row.id
    await jobs.run_all()
    return card_id


@pytest.mark.parametrize("kind", ["up_to", "domains"])
async def test_a_pruned_signal_keeps_the_suggestion_from_whoever_may_not_see_its_run(
    app_session: AppSessionFactory,
    redis_url: str,
    _jobs: Jobs,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    """R70, on a suggestion as it is really made, refreshed and accepted."""
    o = await _office(app_session)
    card: dict[str, Any] = {}
    if kind == "domains":
        await mail_capa(app_session, o, monkeypatch)
        card = to_domains("partner.de")
    await _member(app_session, o, "other-admin", seat=(o.dept, "dept_viewer", True))
    hidden = await _approve_reading(app_session, o, _jobs, f"crm:member:{o.editor}", **card)
    await _approve(app_session, o, _jobs, 4, **card)
    row = await _open_one(app_session, o)
    assert row.pattern == kind
    async with app_session(o.tenant) as db:
        signals = list(await db.scalars(select(m.RuleSignal)))
        assert set(row.evidence["approvals"]) == {str(s.approval_id) for s in signals}
        [pruned] = [s for s in signals if s.approval_id == hidden]
        await db.delete(pruned)
    other = _h(o.tenant, "other-admin", "org_admin")
    async with _http() as c:
        assert (await c.get(_url(o), headers=other)).json() == []
        [seen] = (await c.get(_url(o), headers=_editor(o))).json()
        assert seen["pattern"] == kind and "approvals" not in str(seen)
        for deed in ("accept", "decline"):
            r = await c.post(_url(o, f"/{row.id}/{deed}"), headers=other, json={})
            assert (r.status_code, r.json()) == (409, {"detail": {"code": "not_open"}}), r.text
        r = await c.post(_url(o, f"/{row.id}/accept"), headers=_editor(o), json={})
        assert r.status_code == 200 and r.json()["state"] == "accepted", r.text


@pytest.mark.parametrize("kind", ["up_to", "domains"])
async def test_the_next_decision_brings_an_older_suggestion_back(
    app_session: AppSessionFactory,
    redis_url: str,
    _jobs: Jobs,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    """R76: written without the ids of its decisions it is nobody's, until the
    refresh writes them. The same suggestion, for whoever may see their runs."""
    o = await _office(app_session)
    card: dict[str, Any] = {}
    if kind == "domains":
        await mail_capa(app_session, o, monkeypatch)
        card = to_domains("partner.de")
    await _member(app_session, o, "other-admin", seat=(o.dept, "dept_viewer", True))
    await _approve_reading(app_session, o, _jobs, f"crm:member:{o.editor}", **card)
    await _approve(app_session, o, _jobs, 4, **card)
    old = await _open_one(app_session, o)
    async with app_session(o.tenant) as db:
        row = await db.get_one(m.RuleSuggestion, old.id)
        row.evidence = {k: v for k, v in row.evidence.items() if k != "approvals"}
    editor, other = _editor(o), _h(o.tenant, "other-admin", "org_admin")
    async with _http() as c:
        for who in (editor, other):
            assert (await c.get(_url(o), headers=who)).json() == []
            for deed in ("accept", "decline"):
                r = await c.post(_url(o, f"/{old.id}/{deed}"), headers=who, json={})
                assert (r.status_code, r.json()) == (409, {"detail": {"code": "not_open"}}), r.text
        await _approve(app_session, o, _jobs, **card)
        [seen] = (await c.get(_url(o), headers=editor)).json()
        assert (seen["id"], seen["pattern"], seen["approved"]) == (str(old.id), kind, 6)
        assert (await c.get(_url(o), headers=other)).json() == []
    new = await _open_one(app_session, o)
    assert (new.proposal, new.bound) == (old.proposal, old.bound)
    async with app_session(o.tenant) as db:
        cards = set(await db.scalars(select(m.RuleSignal.approval_id)))
    assert set(new.evidence["approvals"]) == {str(c) for c in cards} and len(cards) == 6
