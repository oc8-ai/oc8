"""May this call's data reach whoever asked. A wrong "allowed" is a data leak,
so every rule is tested with the case it must NOT cover as well."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest

from oc8 import models as m
from oc8.connections.tool_connection import RETIRED_KEY
from oc8.data_rights.asker import AUTOMATIC, OUTSIDE, UNIDENTIFIED, Asker
from oc8.data_rights.decide import DataVerdict, decide_data
from tests.conftest import AppSessionFactory
from tests.data_rights.rights import ALL_ODOO, World, custom, in_days, odoo

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas")]

ODOO = "odoo"
ACCOUNTING = {"model": "account.move", "fields": ["name"]}
SALES = {"model": "sale.order", "fields": ["name"]}
UNLISTED = {"model": "x_maintenance.contract", "fields": ["name"]}


@pytest.fixture
def world(app_session: AppSessionFactory) -> World:
    return World(app_session)


def person(member_id: uuid.UUID) -> Asker:
    return Asker("person", member_id)


async def _decide(
    world: World,
    agent: m.Agent,
    asker: Asker,
    arguments: dict[str, Any] | None = None,
    *,
    conn: m.McpConnection | None = None,
    tool: str = "search_records",
    own_account: bool = False,
    now: dt.datetime | None = None,
) -> DataVerdict:
    async with world.app_session(world.tenant) as db:
        return await decide_data(
            db,
            asker=asker,
            agent=agent,
            conn=conn or odoo(world.tenant),
            tool=tool,
            arguments=ACCOUNTING if arguments is None else arguments,
            own_account=own_account,
            now=now,
        )


def test_the_tool_key_is_the_connections_name() -> None:
    assert odoo(uuid.uuid4()).name == ODOO


@pytest.mark.parametrize(
    ("setup", "allowed", "reason"),
    [
        ("own_login", True, "own_login"),
        ("no_release", False, "not_released"),
        ("sales_released_asks_sales", True, "released"),
        ("sales_released_asks_accounting", False, "not_released"),
        ("released_to_another_department", False, "not_released"),
        ("only_personal_department", False, "not_released"),
        ("agent_released_to_their_department", True, "agent_released"),
        ("agent_released_to_another_department", False, "not_released"),
        ("unlisted_model_with_all_areas_released", False, "unplaced"),
        ("admin_without_release", False, "not_released"),
        ("unidentified", False, "unidentified"),
        ("outside_conversation_released", True, "agent_released"),
        ("automatic_not_released", True, "automatic"),
        ("automatic_unlisted_model", True, "automatic"),
        ("automatic_after_review", True, "automatic"),
        ("existing_agent_in_review", True, "review"),
        ("existing_agent_after_review", False, "not_released"),
        ("oscar_with_review_date", False, "not_released"),
    ],
)
async def test_decide_data(world: World, setup: str, allowed: bool, reason: str) -> None:
    team, other = await world.team(), await world.team("Other")
    fields: dict[str, Any] = {}
    if setup == "existing_agent_in_review":
        fields = {"data_rights_review_until": in_days(1)}
    elif setup in ("existing_agent_after_review", "automatic_after_review"):
        fields = {"data_rights_review_until": in_days(-1)}
    elif setup == "oscar_with_review_date":
        fields = {"data_rights_review_until": in_days(1), "is_tenant_assistant": True}
    agent = await world.agent(team, **fields)
    if setup == "only_personal_department":
        anna = await world.person("anna")
        await world.release(await world.personal(anna), ODOO, ALL_ODOO)
    elif setup == "admin_without_release":
        # Sees every team, which is no seat in one that has a release (R138).
        anna = await world.person("anna", all_departments=True)
        await world.release(team, ODOO, ALL_ODOO)
    else:
        anna = await world.person("anna", team)
    asker = person(anna)
    arguments = ACCOUNTING
    if setup.startswith("sales_released"):
        await world.release(team, ODOO, {"sales"})
        arguments = SALES if setup.endswith("asks_sales") else ACCOUNTING
    elif setup == "released_to_another_department":
        await world.release(other, ODOO, ALL_ODOO)
    elif setup == "agent_released_to_their_department":
        await world.release_agent(agent, ODOO, {"accounting"}, team)
    elif setup == "agent_released_to_another_department":
        await world.release_agent(agent, ODOO, {"accounting"}, other)
    elif setup == "unlisted_model_with_all_areas_released":
        await world.release(team, ODOO, ALL_ODOO | {"all"})
        arguments = UNLISTED
    elif setup == "unidentified":
        await world.release(team, ODOO, ALL_ODOO)
        asker = UNIDENTIFIED
    elif setup == "outside_conversation_released":
        await world.release_agent(agent, ODOO, {"accounting"}, None)
        asker = OUTSIDE
    elif setup.startswith("automatic"):
        asker = AUTOMATIC
        arguments = UNLISTED if setup == "automatic_unlisted_model" else ACCOUNTING

    verdict = await _decide(world, agent, asker, arguments, own_account=setup == "own_login")

    assert (verdict.allowed, verdict.reason) == (allowed, reason)
    expected = {"sales"} if arguments is SALES else {"accounting"}
    assert verdict.areas == (frozenset() if arguments is UNLISTED else expected)


# ------------------------------------------------------------ nothing to protect


async def test_a_call_that_returns_no_records_needs_no_release(world: World) -> None:
    agent = await world.agent(await world.team())
    verdict = await _decide(world, agent, UNIDENTIFIED, {}, tool="list_models")
    assert verdict == DataVerdict(True, "no_data", frozenset())


async def test_a_system_without_a_login_needs_no_release(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = await world.agent(await world.team())
    monkeypatch.setattr("oc8.data_rights.decide.is_data_system", lambda _conn: False)
    verdict = await _decide(world, agent, UNIDENTIFIED, UNLISTED)
    assert verdict == DataVerdict(True, "no_data", frozenset())


async def test_a_connection_of_another_organisation_is_blocked(world: World) -> None:
    team = await world.team()
    agent = await world.agent(team, data_rights_review_until=in_days(1))
    await world.release(team, ODOO, ALL_ODOO)
    anna = await world.person("anna", team)
    foreign = odoo(uuid.uuid4())
    for asker in (person(anna), UNIDENTIFIED, AUTOMATIC):
        verdict = await _decide(world, agent, asker, conn=foreign, own_account=True)
        assert (verdict.allowed, verdict.areas) == (False, frozenset())
    # Not even a call that returns no records.
    assert not (
        await _decide(world, agent, AUTOMATIC, {}, conn=foreign, tool="list_models")
    ).allowed


# ------------------------------------------------------------------- own login


@pytest.mark.parametrize("asker", [UNIDENTIFIED, OUTSIDE])
async def test_nobody_known_has_no_login_of_their_own(world: World, asker: Asker) -> None:
    """An event may run through its trigger creator's login: it is not the
    sender's."""
    agent = await world.agent(await world.team())
    assert not (await _decide(world, agent, asker, own_account=True)).allowed


async def test_a_member_who_left_has_no_rights(world: World) -> None:
    team = await world.team()
    agent = await world.agent(team)
    anna = await world.person("anna", team)
    await world.release(team, ODOO, ALL_ODOO)
    await world.release_agent(agent, ODOO, {"all"}, team)
    await world.release_agent(agent, ODOO, {"all"}, None)
    assert (await _decide(world, agent, person(anna))).allowed
    await world.change(m.OrgMember, anna, deleted_at=in_days(0))
    for own_account in (False, True):
        verdict = await _decide(world, agent, person(anna), own_account=own_account)
        assert (verdict.allowed, verdict.reason) == (False, "unidentified")


async def test_a_member_of_another_organisation_has_no_rights(world: World) -> None:
    team = await world.team()
    agent = await world.agent(team)
    await world.release(team, ODOO, ALL_ODOO)
    stranger = await World(world.app_session).person("eve")
    verdict = await _decide(world, agent, person(stranger), own_account=True)
    assert (verdict.allowed, verdict.reason) == (False, "unidentified")


# ---------------------------------------------------------- department releases


async def test_releases_of_several_teams_add_up(world: World) -> None:
    first, second = await world.team("A"), await world.team("B")
    agent = await world.agent(first)
    await world.release(first, ODOO, {"sales"})
    await world.release(second, ODOO, {"contacts"})
    # The lead's e-mail address is the contact's.
    call = {"model": "crm.lead", "fields": ["name", "email_from"]}
    both = await world.person("anna", first, second)
    one = await world.person("bert", first)
    verdict = await _decide(world, agent, person(both), call)
    assert verdict == DataVerdict(True, "released", frozenset({"sales", "contacts"}))
    assert not (await _decide(world, agent, person(one), call)).allowed


async def test_a_release_holds_for_its_system_only(world: World) -> None:
    team = await world.team()
    agent = await world.agent(team)
    anna = await world.person("anna", team)
    await world.release(team, "billing", {"all"})
    assert (await _decide(world, agent, person(anna), conn=custom(world.tenant))).allowed
    assert not (
        await _decide(world, agent, person(anna), conn=custom(world.tenant, "payroll"))
    ).allowed
    # `all` of an unmapped system is no wildcard for a mapped one.
    await world.release(team, ODOO, {"all"})
    assert not (await _decide(world, agent, person(anna))).allowed


@pytest.mark.parametrize("gone", ["seat", "department"])
async def test_a_withdrawn_seat_or_archived_department_releases_nothing(
    world: World, gone: str
) -> None:
    team = await world.team()
    agent = await world.agent(await world.team("Agents"))
    anna = await world.person("anna", team)
    await world.release(team, ODOO, {"accounting"})
    await world.release_agent(agent, ODOO, {"all"}, team)
    assert (await _decide(world, agent, person(anna))).reason == "released"
    if gone == "department":
        await world.change(m.Department, team, deleted_at=in_days(0))
    else:
        async with world.app_session(world.tenant) as db:
            from sqlalchemy import update

            await db.execute(
                update(m.OrgMemberDepartment)
                .where(m.OrgMemberDepartment.member_id == anna)
                .values(revoked_at=in_days(0))
            )
    assert (await _decide(world, agent, person(anna))).reason == "not_released"


# --------------------------------------------------------------- agent releases


async def test_an_agent_release_must_cover_every_area(world: World) -> None:
    team = await world.team()
    agent = await world.agent(team)
    anna = await world.person("anna", team)
    await world.release_agent(agent, ODOO, {"sales"}, team)
    call = {"model": "crm.lead", "fields": ["name", "email_from"]}
    assert not (await _decide(world, agent, person(anna), call)).allowed
    assert not (await _decide(world, agent, person(anna), UNLISTED)).allowed


@pytest.mark.parametrize("arguments", [ACCOUNTING, UNLISTED])
async def test_an_agent_released_with_everything_covers_unplaced_calls(
    world: World, arguments: dict[str, Any]
) -> None:
    team = await world.team()
    agent = await world.agent(team)
    anna, bert = await world.person("anna", team), await world.person("bert")
    await world.release_agent(agent, ODOO, {"all"}, team)
    assert (await _decide(world, agent, person(anna), arguments)).reason == "agent_released"
    # Its audience is that department and nobody else, another agent none.
    for asker in (person(bert), OUTSIDE, UNIDENTIFIED):
        assert not (await _decide(world, agent, asker, arguments)).allowed
    other = await world.agent(team)
    assert not (await _decide(world, other, person(anna), arguments)).allowed


async def test_a_conversation_release_covers_outside_people_only(world: World) -> None:
    team = await world.team()
    agent = await world.agent(team)
    anna = await world.person("anna", team)
    await world.release_agent(agent, ODOO, {"all"}, None)
    assert (await _decide(world, agent, OUTSIDE, UNLISTED)).reason == "agent_released"
    for asker in (UNIDENTIFIED, person(anna)):
        assert not (await _decide(world, agent, asker)).allowed


async def test_a_deleted_agent_releases_nothing(world: World) -> None:
    team = await world.team()
    agent = await world.agent(team, data_rights_review_until=in_days(1))
    anna = await world.person("anna", team)
    await world.release_agent(agent, ODOO, {"all"}, team)
    await world.change(m.Agent, agent.id, deleted_at=in_days(0))
    # `agent` is the row as it was loaded before.
    assert not (await _decide(world, agent, person(anna))).allowed


# ----------------------------------------------------------------------- review


async def test_the_review_ends_at_its_date(world: World) -> None:
    until = in_days(1)
    agent = await world.agent(await world.team(), data_rights_review_until=until)
    just_before = until - dt.timedelta(seconds=1)
    for asker in (UNIDENTIFIED, OUTSIDE):
        assert (await _decide(world, agent, asker, now=just_before)).reason == "review"
        assert (await _decide(world, agent, asker, now=until)).reason == "unidentified"


@pytest.mark.parametrize("arguments", [UNLISTED, {"model": "account.move"}])
@pytest.mark.parametrize("known", [True, False])
async def test_an_agent_in_review_works_as_before_with_unplaced_calls(
    world: World, known: bool, arguments: dict[str, Any]
) -> None:
    team = await world.team()
    asker = person(await world.person("anna", team)) if known else UNIDENTIFIED
    until = in_days(1)
    agent = await world.agent(team, data_rights_review_until=until)
    verdict = await _decide(world, agent, asker, arguments)
    assert verdict == DataVerdict(True, "review", frozenset())
    verdict = await _decide(world, agent, asker, arguments, now=until)
    assert verdict == DataVerdict(False, "unplaced", frozenset())


async def test_the_review_opens_no_unplaced_call_to_oscar_or_a_new_agent(world: World) -> None:
    team = await world.team()
    oscar = await world.agent(team, data_rights_review_until=in_days(1), is_tenant_assistant=True)
    for agent in (oscar, await world.agent(team)):
        verdict = await _decide(world, agent, UNIDENTIFIED, UNLISTED)
        assert verdict == DataVerdict(False, "unplaced", frozenset())


async def test_a_review_ended_meanwhile_ends_for_a_loaded_agent(world: World) -> None:
    agent = await world.agent(await world.team(), data_rights_review_until=in_days(1))
    await world.change(m.Agent, agent.id, data_rights_review_until=None)
    assert not (await _decide(world, agent, UNIDENTIFIED)).allowed


# ---------------------------------------------------------- one name, two systems


@pytest.mark.parametrize("other", ["by_hand", "capa"])
async def test_a_release_opens_no_name_two_systems_share(world: World, other: str) -> None:
    """The second one appeared after the release, by a path that takes no lock
    on the name (a restore, a row made on the fly)."""
    team = await world.team()
    agent = await world.agent(team)
    anna = await world.person("anna", team)
    first = await world.system(custom(world.tenant, ODOO))
    await world.release(team, ODOO, {"all", *ALL_ODOO})
    await world.release_agent(agent, ODOO, {"all"}, team)
    await world.release_agent(agent, ODOO, {"all"}, None)
    for asker in (person(anna), OUTSIDE):
        assert (await _decide(world, agent, asker, conn=first)).allowed
    second = odoo(world.tenant) if other == "capa" else custom(world.tenant, ODOO)
    if other == "capa":
        # Not stored yet: the row a run is about to make.
        assert not (await _decide(world, agent, person(anna), conn=second)).allowed
    await world.system(second)
    for conn in (first, second):
        verdict = await _decide(world, agent, person(anna), conn=conn)
        assert (verdict.allowed, verdict.reason) == (False, "not_released")
        assert not (await _decide(world, agent, OUTSIDE, conn=conn)).allowed
        verdict = await _decide(world, agent, person(anna), conn=conn, own_account=True)
        assert verdict.reason == "own_login"
        assert (await _decide(world, agent, AUTOMATIC, conn=conn)).reason == "automatic"
    await world.change(m.Agent, agent.id, data_rights_review_until=in_days(1))
    assert (await _decide(world, agent, person(anna), conn=first)).reason == "review"


async def test_the_rows_of_one_capa_are_one_system(world: World) -> None:
    team, other = await world.team(), await world.team("Other")
    agent = await world.agent(team)
    anna = await world.person("anna", team)
    rows = [odoo(world.tenant) for _ in range(3)]
    rows[0].department_id, rows[1].department_id = team, other
    retired = custom(world.tenant, ODOO)
    retired.config = {RETIRED_KEY: str(uuid.uuid4())}
    for row in (*rows, retired):
        await world.system(row)
    await world.release(team, ODOO, {"accounting"})
    for row in rows:
        assert (await _decide(world, agent, person(anna), conn=row)).reason == "released"
