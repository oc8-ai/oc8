"""Switching a system on for the map, and what empties it again."""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
import json
import logging
import time
import uuid
from typing import Any, get_args

import pytest
from sqlalchemy import select, text

from oc8 import models as m
from oc8.auth import Principal
from oc8.capas.discovery import find_plugin
from oc8.capas.materialise import materialise_plugin_data
from oc8.connections.revoke import delete_credential_with_secrets, revoke_oauth_connection
from oc8.connections.tool_connection import RETIRED_KEY
from oc8.credentials.service import delete_credential, update_credential
from oc8.data_rights import systems
from oc8.data_rights.releases import lock_systems
from oc8.data_rights.systems import (
    add_made_by_a_call,
    target_of,
    withdraw_if_new_target,
    withdraw_unless_kept,
)
from oc8.world import sources
from oc8.world.joins import hold
from oc8.world.problems import Problem
from oc8.world.sources import connection_removed, follow, place_of, source_of, stop
from tests.connections.helpers import api, headers, oauth_row
from tests.data_rights.rights import custom, odoo
from tests.world.source import ADMIN, MARKER, Bridge, Company, records

pytestmark = pytest.mark.asyncio

URL = "/api/v1/world/sources"
NOW = dt.datetime.now(dt.UTC).isoformat()


async def call(
    acme: Company, method: str, path: str = "", *, role: str = "org_admin", **body: Any
) -> Any:
    async with api() as client:
        return await client.request(
            method,
            f"{URL}{path}",
            json=body or None,
            headers=headers(acme.tenant, ADMIN, role),
        )


def chosen(acme: Company, login: uuid.UUID | None = None) -> dict[str, str]:
    return {"connectionId": str(acme.conn.id), "credentialId": str(login or acme.login)}


async def switched_on(acme: Company) -> uuid.UUID:
    r = await call(acme, "POST", **chosen(acme))
    assert r.status_code == 201, r.text
    return uuid.UUID(r.json()["id"])


async def events(acme: Company) -> list[tuple[str, dict[str, Any]]]:
    async with acme.app_session(acme.tenant) as db:
        rows = await db.scalars(
            select(m.AuditEvent).where(m.AuditEvent.category == "world").order_by(m.AuditEvent.seq)
        )
        return [(row.action, row.resource) for row in rows]


# ------------------------------------------------------------------- the place


async def test_a_place_is_where_the_login_leads(acme: Company) -> None:
    def place(**values: Any) -> str:
        fields = {"url": "https://odoo.acme.test", "database": "acme", "username": "a", **values}
        return place_of(
            acme.conn, m.Credential(credential_type="odoo_login", field_values=fields, name="x")
        )

    same = place()
    assert place(url="https://ODOO.acme.test/") == place(url=" HTTPS://odoo.acme.test ") == same
    # Who logs in is not where.
    assert place(username="b") == same
    others = {
        same,
        place(database="Acme"),
        place(database="other"),
        place(url="https://odoo.acme.test:8443"),
        place(url="http://odoo.acme.test"),
        place(url="https://new.acme.test"),
        place(url=None),
    }
    assert len(others) == 7


async def test_every_login_has_a_place(acme: Company) -> None:
    first = m.OAuthConnection(provider="microsoft", account_label="a@x", azure_tenant_id="T1")
    again = m.OAuthConnection(provider="microsoft", account_label="a@x", azure_tenant_id="t1")
    other = m.OAuthConnection(provider="microsoft", account_label="a@x", azure_tenant_id="t2")
    nobody = m.OAuthConnection(provider="microsoft", account_label="b@x")
    hand_made = custom(acme.tenant)
    hand_made.id = uuid.uuid4()
    empty = m.Credential(credential_type="y", field_values={}, name="x")
    assert place_of(acme.conn, first) == place_of(acme.conn, again)
    places = [place_of(acme.conn, login) for login in (first, other, nobody, empty)]
    places += [place_of(hand_made, login) for login in (first, empty)]
    assert len(set(places)) == 6 and all(len(place) == 64 for place in places)


# -------------------------------------------------------------------- switching


async def test_a_member_may_not_switch_on(acme: Company, bridge: Bridge) -> None:
    source = await switched_on(acme)
    for role in ("member", "operator", "auditor", "dept_manager"):
        for method, path in (
            ("GET", ""),
            ("POST", ""),
            ("POST", "/preview"),
            ("PATCH", f"/{source}"),
            ("DELETE", f"/{source}"),
        ):
            r = await call(acme, method, path, role=role, **chosen(acme))
            assert r.status_code == 403, (role, method, path)
    assert bridge.calls == []


async def test_a_personal_login_is_refused(acme: Company, bridge: Bridge) -> None:
    anna = await acme.person("anna")
    own = await acme.credential(owner=anna)
    mailbox = await oauth_row(acme.app_session, acme.tenant, owner=anna)
    source = await switched_on(acme)
    signed_in = {"connectionId": str(acme.conn.id), "oauthConnectionId": str(mailbox)}
    for body in (chosen(acme, own), signed_in):
        login = {key: value for key, value in body.items() if key != "connectionId"}
        for r in (
            await call(acme, "POST", **body),
            await call(acme, "POST", "/preview", **body),
            await call(acme, "PATCH", f"/{source}", **login),
        ):
            assert (r.status_code, r.json()["detail"]) == (422, {"code": "personal_login"})
    assert bridge.calls == []
    stored = await acme.source(source)
    assert stored is not None and stored.credential_id == acme.login


async def test_another_organisations_rows_are_unknown(acme: Company, bridge: Bridge) -> None:
    """The foreign keys alone would take them."""
    other = await Company(acme.app_session).set_up()
    theirs = await switched_on(other)
    for body, code in (
        ({**chosen(acme), "connectionId": str(other.conn.id)}, "unknown_connection"),
        (chosen(acme, other.login), "unknown_login"),
    ):
        for path in ("", "/preview"):
            r = await call(acme, "POST", path, **body)
            assert (r.status_code, r.json()["detail"]["code"]) == (404, code)
    changes: list[tuple[str, dict[str, Any]]] = [("PATCH", {"paused": True}), ("DELETE", {})]
    for method, change in changes:
        r = await call(acme, method, f"/{theirs}", **change)
        assert (r.status_code, r.json()["detail"]["code"]) == (404, "unknown_source")
    assert (await call(acme, "GET")).json() == []
    assert await other.source(theirs) is not None


async def test_what_has_no_map_cannot_be_switched_on(acme: Company, bridge: Bridge) -> None:
    by_hand = await acme.system(custom(acme.tenant))
    pretending = odoo(acme.tenant)
    pretending.name = "own"
    pretending.config = {**pretending.config, "_custom_capa": True}
    pretending = await acme.system(pretending)
    s3 = await acme.credential()
    await acme.change(m.Credential, s3, credential_type="s3_api")
    for body, code in (
        ({**chosen(acme), "connectionId": str(by_hand.id)}, "no_map"),
        ({**chosen(acme), "connectionId": str(pretending.id)}, "no_map"),
        (chosen(acme, s3), "wrong_login"),
    ):
        for path in ("", "/preview"):
            r = await call(acme, "POST", path, **body)
            assert (r.status_code, r.json()["detail"]) == (422, {"code": code})


async def test_one_login_is_named(acme: Company) -> None:
    for body in (
        {"connectionId": str(acme.conn.id)},
        {**chosen(acme), "oauthConnectionId": str(uuid.uuid4())},
    ):
        assert (await call(acme, "POST", **body)).status_code == 422


async def test_it_is_switched_on_once(acme: Company) -> None:
    await switched_on(acme)
    r = await call(acme, "POST", **chosen(acme))
    assert (r.status_code, r.json()["detail"]) == (409, {"code": "already_on"})


async def test_pause_go_on_and_off(acme: Company) -> None:
    source = await switched_on(acme)
    await acme.fill(source)
    paused = await call(acme, "PATCH", f"/{source}", paused=True)
    assert (paused.status_code, paused.json()["state"]) == (200, "paused")
    assert await acme.rows() == 2
    await acme.change(m.WorldSource, source, problem="login_refused")
    went_on = await call(acme, "PATCH", f"/{source}", paused=False)
    assert (went_on.json()["state"], went_on.json()["problem"]) == ("filling", None)
    [listed] = (await call(acme, "GET")).json()
    assert listed == went_on.json()
    assert (listed["name"], listed["login"]) == (acme.conn.name, "Reader")
    assert (await call(acme, "DELETE", f"/{source}")).status_code == 204
    assert (await acme.source(source), await acme.rows()) == (None, 0)
    assert [action for action, _ in await events(acme)] == [
        "world.source_on",
        "world.source_paused",
        "world.source_resumed",
        "world.source_off",
    ]


async def test_another_login_of_the_same_place_keeps_the_rows(acme: Company) -> None:
    source = await acme.on(without_optional={"project.task": NOW})
    second = await acme.credential(username="second")
    r = await call(acme, "PATCH", f"/{source}", credentialId=str(second))
    assert r.status_code == 200, r.text
    stored = await acme.source(source)
    assert stored is not None and stored.credential_id == second
    assert (await acme.rows(), stored.without_optional) == (2, {})
    elsewhere = await acme.credential(database="other")
    await call(acme, "PATCH", f"/{source}", credentialId=str(elsewhere))
    moved = await acme.source(source)
    assert moved is not None and moved.target != stored.target
    assert (await acme.rows(), moved.state) == (0, "filling")


async def test_a_login_is_changed_for_the_address_as_it_is_then(
    acme: Company, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The connection moves after it was read and before the source is held."""
    source = await acme.on()
    second = await acme.credential()

    async def moved_first(db: Any, tenant: uuid.UUID, source_id: uuid.UUID) -> m.WorldSource:
        async with acme.app_session(acme.tenant) as other:
            conn = await other.get_one(m.McpConnection, acme.conn.id)
            conn.server_url = "https://mcp.acme.test"
            await follow(other, conn)
        return await source_of(db, tenant, source_id)

    monkeypatch.setattr("oc8.api.v1.world.source_of", moved_first)
    r = await call(acme, "PATCH", f"/{source}", credentialId=str(second))
    assert r.status_code == 200, r.text
    async with acme.app_session(acme.tenant) as db:
        stored = await db.get_one(m.WorldSource, source)
        conn = await db.get_one(m.McpConnection, acme.conn.id)
        assert stored.target == place_of(conn, await db.get_one(m.Credential, second))


async def test_a_source_without_a_login_does_not_go_on(acme: Company) -> None:
    source = await acme.on(state="failed", credential_id=None)
    r = await call(acme, "PATCH", f"/{source}", paused=False)
    assert (r.status_code, r.json()["detail"]) == (409, {"code": "login_missing"})


# ------------------------------------------------------------------ what empties


async def edit(acme: Company, login: uuid.UUID, **values: str) -> None:
    async with acme.app_session(acme.tenant) as db:
        await update_credential(db, tenant_id=acme.tenant, credential_id=login, field_values=values)


@pytest.mark.parametrize("change", [{"database": "other"}, {"url": "https://new.acme.test"}])
async def test_another_database_empties_the_map(
    acme: Company, bridge: Bridge, change: dict[str, str]
) -> None:
    source = await acme.on()
    before = await acme.source(source)
    await edit(acme, acme.login, username="somebody", password="new")
    assert await acme.rows() == 2
    await edit(acme, acme.login, **change)
    after = await acme.source(source)
    assert before is not None and after is not None
    assert (await acme.rows(), after.state) == (0, "filling")
    assert after.target != before.target
    # And back again: what is there now is of the place it says.
    await acme.fill(source)
    await edit(acme, acme.login, url="https://odoo.acme.test", database="acme")
    again = await acme.source(source)
    assert again is not None and (await acme.rows(), again.target) == (0, before.target)


async def test_an_address_changed_past_the_service_is_noticed(acme: Company) -> None:
    source = await acme.on()
    await acme.change(m.Credential, acme.login, field_values={"url": "https://new.acme.test"})
    assert await acme.rows() == 2
    async with acme.app_session(acme.tenant) as db:
        await follow(db, await db.get_one(m.McpConnection, acme.conn.id))
    assert await acme.rows() == 0
    assert (await acme.source(source)) is not None


async def test_an_edited_login_is_asked_for_everything_again(acme: Company) -> None:
    source = await acme.on(without_optional={"project.task": NOW})
    await edit(acme, acme.login, username="somebody")
    stored = await acme.source(source)
    assert stored is not None and stored.without_optional == {}


@pytest.mark.parametrize("state", ["filling", "live"])
@pytest.mark.parametrize("problem", ["login_refused", "login_incomplete", "kind_not_readable"])
async def test_a_corrected_login_starts_the_source_again(
    acme: Company, bridge: Bridge, state: str, problem: Problem
) -> None:
    source = await acme.on(state=state)
    async with acme.app_session(acme.tenant) as db:
        await stop(db, await source_of(db, acme.tenant, source), problem)
    stopped = await acme.source(source)
    assert stopped is not None and (stopped.state, stopped.problem) == ("failed", problem)
    await edit(acme, acme.login, password="new")
    stored = await acme.source(source)
    assert stored is not None and (stored.state, stored.problem) == (state, None)
    assert await acme.rows() == 2
    found = await events(acme)
    assert [action for action, _ in found] == ["world.source_stopped", "world.source_resumed"]
    assert found[1][1]["state"] == state


async def test_a_stop_for_another_reason_outlasts_an_edited_login(
    acme: Company, bridge: Bridge
) -> None:
    source = await acme.on(state="failed", problem="no_map")
    await edit(acme, acme.login, password="new")
    stored = await acme.source(source)
    assert stored is not None and (stored.state, stored.problem) == ("failed", "no_map")
    assert await events(acme) == []


async def test_a_source_somebody_paused_is_not_started_by_a_login(
    acme: Company, bridge: Bridge
) -> None:
    source = await acme.on()
    async with acme.app_session(acme.tenant) as db:
        await stop(db, await source_of(db, acme.tenant, source), "login_refused")
    await call(acme, "PATCH", f"/{source}", paused=True)
    await edit(acme, acme.login, password="new")
    stored = await acme.source(source)
    assert stored is not None and stored.state == "paused"
    assert (await events(acme))[-1][0] == "world.source_paused"


async def test_a_pass_does_not_end_a_pause(acme: Company) -> None:
    source = await acme.on(state="paused")
    async with acme.app_session(acme.tenant) as db:
        await stop(db, await source_of(db, acme.tenant, source), "login_refused")
    stored = await acme.source(source)
    assert stored is not None and stored.state == "paused"


async def test_an_emptied_source_forgets_what_it_was(acme: Company) -> None:
    """Its rows are gone: starting again as `live` would leave them missing."""
    source = await acme.on(state="live")
    async with acme.app_session(acme.tenant) as db:
        await stop(db, await source_of(db, acme.tenant, source), "login_refused")
    await edit(acme, acme.login, database="other")
    stored = await acme.source(source)
    assert stored is not None
    assert (await acme.rows(), stored.state, stored.stopped_from) == (0, "filling", None)


async def test_a_removed_connection_is_locked_before_its_source(acme: Company) -> None:
    """As a rename does: the other way round the two wait for each other."""
    source = await acme.on()

    async def remove() -> None:
        async with acme.app_session(acme.tenant) as db:
            await connection_removed(db, await db.get_one(m.McpConnection, acme.conn.id))

    async with acme.app_session(acme.tenant) as renaming:
        await renaming.execute(
            select(m.McpConnection.id).where(m.McpConnection.id == acme.conn.id).with_for_update()
        )
        removing = asyncio.create_task(remove())
        await asyncio.sleep(1)
        assert not removing.done()
        # Free, as the removal waits for the connection and holds nothing yet.
        await renaming.execute(text("SET LOCAL lock_timeout = '2s'"))
        assert await source_of(renaming, acme.tenant, source) is not None
    await asyncio.wait_for(removing, timeout=10)
    assert await acme.source(source) is None


async def test_a_paused_source_stays_paused(acme: Company) -> None:
    source = await acme.on(state="paused")
    await edit(acme, acme.login, database="other")
    stored = await acme.source(source)
    assert stored is not None and (await acme.rows(), stored.state) == (0, "paused")


async def test_another_directory_empties_the_map(
    acme: Company, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sign-in's place changes in one function, whatever the capa."""
    from oc8.oauth import provisioning

    done: list[str] = []

    async def nothing(*_: Any, **__: Any) -> str:
        done.append("asked")
        return "token"

    async def held(*asked: Any) -> None:
        done.append("map")
        await hold(*asked)

    monkeypatch.setattr(sources, "hold", held)
    for name in ("store_secret", "get_access_token", "_prove_graph_access"):
        monkeypatch.setattr(provisioning, name, nothing)
    app = await oauth_row(
        acme.app_session,
        acme.tenant,
        owner=None,
        label="app-id",
        grant_type="client_credentials",
    )
    source = await acme.on(credential_id=None, oauth_connection_id=app)
    async with acme.app_session(acme.tenant) as db:
        stored = await db.get_one(m.WorldSource, source)
        login = await db.get_one(m.OAuthConnection, app)
        login.azure_tenant_id = "one"
        stored.target = place_of(await db.get_one(m.McpConnection, acme.conn.id), login)
    for directory, left in (("ONE", 2), ("two", 0)):
        done.clear()
        async with api() as client:
            r = await client.post(
                "/api/v1/oauth/microsoft/service-connection",
                json={"azureTenantId": directory, "clientId": "app-id", "clientSecret": "s"},
                headers=headers(acme.tenant, ADMIN, "org_admin"),
            )
        assert r.status_code == 200, r.text
        assert await acme.rows() == left
        # Microsoft may take long to answer, and the map is everybody's.
        assert done[:3] == ["asked"] * 3 and set(done[3:]) == {"map"}


async def test_a_renamed_connection_fills_again(acme: Company) -> None:
    source = await switched_on(acme)
    await acme.fill(source)
    async with api() as client:
        r = await client.patch(
            f"/api/v1/mcp/connections/{acme.conn.id}",
            json={"name": "erp"},
            headers=headers(acme.tenant, ADMIN, "org_admin"),
        )
    assert r.status_code == 200, r.text
    stored = await acme.source(source)
    assert stored is not None
    assert (await acme.rows(), stored.state, stored.credential_id) == (0, "filling", acme.login)
    assert (await events(acme))[-1][0] == "world.source_emptied"


async def test_a_name_another_row_keeps_empties_all_the_same(acme: Company) -> None:
    """Releases stay with a second row of the system; the renamed one's records
    have another name now."""
    await acme.on()
    await acme.system(odoo(acme.tenant))
    async with acme.app_session(acme.tenant) as db:
        conn = await db.get_one(m.McpConnection, acme.conn.id)
        conn.name = "erp"
        await db.flush()
        await withdraw_unless_kept(db, principal=principal(acme), name="odoo", conn=conn)
    assert await acme.rows() == 0


def principal(acme: Company) -> Principal:
    return Principal(subject=ADMIN, tenant_id=acme.tenant, role="org_admin", kind="operator")


async def test_a_capa_update_keeps_the_map_and_what_people_decided(acme: Company) -> None:
    """The bridge is another version; the records are where they were."""
    source = await acme.on()
    before = await acme.source(source)
    found = find_plugin("odoo_mcp")
    assert before is not None and found is not None and found.manifest is not None
    async with acme.app_session(acme.tenant) as db:
        capa = (await db.scalars(select(m.Capa))).one()
        updated = copy.deepcopy(dict(found.manifest))
        updated["tool_pack"]["connections"][0]["config"]["args"] = ["-m", "bridge", "2"]
        first, second = (
            m.CapaVersion(
                tenant_id=acme.tenant,
                capa_id=capa.id,
                semver=semver,
                manifest=manifest,
                artifact_hash=semver.encode(),
            )
            for semver, manifest in (("98.0.0", dict(found.manifest)), ("99.0.0", updated))
        )
        db.add_all([first, second])
        await db.flush()
        await materialise_plugin_data(db, tenant_id=acme.tenant, version=second)
    async with acme.app_session(acme.tenant) as db:
        conn = await db.get_one(m.McpConnection, acme.conn.id)
        assert conn.config["args"] == ["-m", "bridge", "2"]
        # These reach a row with its setup.
        conn.config = {**conn.config, "requirements": ["bridge==2"]}
        await db.flush()
        await withdraw_if_new_target(db, principal=None, conn=conn, known=set())
        # What a correction is held against (`WorldCorrection.a_target`).
        assert place_of(conn, await db.get_one(m.Credential, acme.login)) == before.target
    after = await acme.source(source)
    assert after is not None
    assert (await acme.rows(), after.state, after.target) == (2, "live", before.target)


async def test_another_command_is_no_other_place(acme: Company) -> None:
    await acme.on()
    async with api() as client:
        r = await client.patch(
            f"/api/v1/mcp/connections/{acme.conn.id}",
            json={"command": "other"},
            headers=headers(acme.tenant, ADMIN, "org_admin"),
        )
    assert r.status_code == 200, r.text
    assert await acme.rows() == 2


async def test_another_address_of_the_connection_empties_the_map(acme: Company) -> None:
    source = await acme.on()
    before = await acme.source(source)
    async with acme.app_session(acme.tenant) as db:
        conn = await db.get_one(m.McpConnection, acme.conn.id)
        conn.server_url = "https://mcp.acme.test"
        await db.flush()
        # A sibling had the target already: the releases stay, the records are
        # from somewhere else all the same.
        await withdraw_if_new_target(db, principal=None, conn=conn, known=set(target_of(conn)))
    after = await acme.source(source)
    assert before is not None and after is not None
    assert (await acme.rows(), after.target != before.target) == (0, True)


async def test_the_name_is_held_before_the_map(
    acme: Company, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As a deletion and a switch do: in another order two would wait for each other."""
    await acme.on()
    taken: list[str] = []
    for where, name, of in ((systems, "lock_systems", lock_systems), (sources, "hold", hold)):

        async def taking(*asked: Any, _name: str = name, _of: Any = of) -> None:
            taken.append(_name)
            await _of(*asked)

        monkeypatch.setattr(where, name, taking)
    async with acme.app_session(acme.tenant) as db:
        conn = await db.get_one(m.McpConnection, acme.conn.id)
        conn.server_url = "https://mcp.acme.test"
        await db.flush()
        await withdraw_if_new_target(db, principal=None, conn=conn, known=set())
    assert taken[0] == "lock_systems" and "hold" in taken


async def test_a_row_made_by_a_run_leaves_the_name_free(acme: Company) -> None:
    """A run may keep its transaction to its end, model calls included."""
    async with acme.app_session(acme.tenant) as run:
        await add_made_by_a_call(run, odoo(acme.tenant))
        async with acme.app_session(acme.tenant) as db:
            await db.execute(text("SET LOCAL lock_timeout = '500ms'"))
            await lock_systems(db, acme.tenant, {acme.conn.name})


async def test_a_connection_that_goes_takes_the_map_along(acme: Company) -> None:
    source = await acme.on()
    async with api() as client:
        r = await client.delete(
            f"/api/v1/mcp/connections/{acme.conn.id}",
            headers=headers(acme.tenant, ADMIN, "org_admin"),
        )
    assert r.status_code == 204, r.text
    assert (await acme.source(source), await acme.rows()) == (None, 0)
    [(action, resource)] = await events(acme)
    assert (action, resource["source_id"]) == ("world.source_removed", str(source))
    assert resource["connection_id"] == str(acme.conn.id)


@pytest.mark.parametrize("way", ["service", "with_secrets", "sign_in"])
async def test_a_removed_login_stops_the_source(acme: Company, way: str) -> None:
    if way == "sign_in":
        app = await oauth_row(acme.app_session, acme.tenant, owner=None)
        source = await acme.on(credential_id=None, oauth_connection_id=app)
    else:
        source = await acme.on()
    async with acme.app_session(acme.tenant) as db:
        if way == "service":
            await delete_credential(db, tenant_id=acme.tenant, credential_id=acme.login, force=True)
        elif way == "with_secrets":
            await delete_credential_with_secrets(db, await db.get_one(m.Credential, acme.login))
        else:
            await revoke_oauth_connection(db, await db.get_one(m.OAuthConnection, app))
        # In the same transaction, not at the next pass.
        assert (await db.scalars(select(m.WorldRef.id))).all() == []
    stored = await acme.source(source)
    assert stored is not None and await acme.rows() == 0
    assert (stored.state, stored.problem) == ("failed", "login_missing")
    assert (stored.credential_id, stored.oauth_connection_id) == (None, None)
    # Another login starts it again.
    second = await acme.credential()
    r = await call(acme, "PATCH", f"/{source}", credentialId=str(second))
    assert (r.json()["state"], r.json()["problem"]) == ("filling", None)


async def test_another_login_removed_changes_nothing(acme: Company) -> None:
    source = await acme.on()
    second = await acme.credential()
    async with acme.app_session(acme.tenant) as db:
        await delete_credential(db, tenant_id=acme.tenant, credential_id=second, force=True)
    stored = await acme.source(source)
    assert stored is not None and (await acme.rows(), stored.state) == (2, "live")


# ------------------------------------------------------------------ the preview


async def test_the_preview_shows_no_record(
    acme: Company, bridge: Bridge, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    sales = await acme.team("Sales")
    await acme.team("Office")
    await acme.personal(acme.admin)
    await acme.release(sales, acme.conn.name, ["contacts", "sales"])
    bridge.records = {
        "res.partner": records(12),
        "crm.lead": records(3),
        "sale.order": records(4),
        "project.project": records(1),
        "project.task": records(2),
        "helpdesk.ticket": [],
    }
    r = await call(acme, "POST", "/preview", **chosen(acme))
    assert r.status_code == 200, r.text
    assert MARKER not in f"{r.text}{caplog.text}"
    body = r.json()
    assert (body["advice"], body["nameShared"]) == ("read_only_login", False)
    areas = {area["area"]: area for area in body["areas"]}
    assert sorted(areas) == ["accounting", "contacts", "projects", "sales", "support"]
    kinds = {kind["entity"]: kind for area in body["areas"] for kind in area["kinds"]}
    assert kinds["res.partner"]["count"] == 12
    assert {"name", "email", "write_date"} <= set(kinds["res.partner"]["fields"])
    assert "comment" not in kinds["res.partner"]["fields"]
    assert (kinds["helpdesk.ticket"]["count"], kinds["helpdesk.ticket"]["problem"]) == (0, None)
    # The login does not open invoices: said as that, and the rest goes on.
    assert (kinds["account.move"]["count"], kinds["account.move"]["problem"]) == (
        None,
        "kind_not_readable",
    )
    assert areas["sales"]["departments"] == [{"id": str(sales), "name": "Sales"}]
    assert areas["accounting"]["departments"] == []
    # At most one record of each kind was even asked for, and nothing is kept.
    assert {call.arguments["limit"] for call in bridge.calls} == {1}
    async with acme.app_session(acme.tenant) as db:
        assert (await db.scalars(select(m.WorldSource.id))).all() == []


async def test_a_shared_name_lets_nobody_see(acme: Company, bridge: Bridge) -> None:
    sales = await acme.team("Sales")
    await acme.release(sales, acme.conn.name, ["contacts"])
    await acme.system(custom(acme.tenant, acme.conn.name))
    body = (await call(acme, "POST", "/preview", **chosen(acme))).json()
    assert body["nameShared"] is True
    assert [area["departments"] for area in body["areas"]] == [[]] * len(body["areas"])


async def test_the_preview_says_when_another_login_empties_the_source(
    acme: Company, bridge: Bridge
) -> None:
    async def elsewhere(login: uuid.UUID) -> bool:
        r = await call(acme, "POST", "/preview", **chosen(acme, login))
        assert r.status_code == 200, r.text
        return bool(r.json()["elsewhere"])

    bridge.records = {"res.partner": records(1)}
    same, other = await acme.credential(username="b"), await acme.credential(database="other")
    # Not switched on yet: nothing to lose.
    assert await elsewhere(other) is False
    source = await acme.on()
    assert (await elsewhere(same), await elsewhere(other)) == (False, True)
    # It is as announced.
    r = await call(acme, "PATCH", f"/{source}", credentialId=str(same))
    assert (r.status_code, await acme.rows()) == (200, 2)
    r = await call(acme, "PATCH", f"/{source}", credentialId=str(other))
    assert (r.status_code, await acme.rows()) == (200, 0)
    # Nothing is stored any more.
    assert await elsewhere(acme.login) is False


async def test_the_preview_leaves_out_fields_the_version_lacks(
    acme: Company, bridge: Bridge
) -> None:
    bridge.records = {"project.task": records(1)}
    bridge.unknown_fields = {"state"}
    body = (await call(acme, "POST", "/preview", **chosen(acme))).json()
    kinds = {kind["entity"]: kind for area in body["areas"] for kind in area["kinds"]}
    assert kinds["project.task"]["count"] == 1
    assert "state" not in kinds["project.task"]["fields"]


@pytest.mark.parametrize(
    ("reason", "code"),
    [("auth", "login_refused"), ("unreachable", "unreachable"), ("invalid", "unreachable")],
)
async def test_the_preview_stops_at_a_login_that_does_not_work(
    acme: Company, bridge: Bridge, reason: str, code: str
) -> None:
    bridge.login_problem = reason
    r = await call(acme, "POST", "/preview", **chosen(acme))
    assert (r.status_code, r.json()["detail"]) == (409, {"code": code})
    assert (len(bridge.calls), MARKER in r.text) == (1, False)


async def test_the_preview_holds_no_row_while_it_waits(acme: Company, bridge: Bridge) -> None:
    """The first kind is refused, so the login is checked; an edit of it by
    somebody else does not wait for the kinds after it."""
    held: list[str] = []

    async def take() -> None:
        async with acme.app_session(acme.tenant) as other:
            for row, id_ in ((m.Credential, acme.login), (m.McpConnection, acme.conn.id)):
                found = await other.scalars(
                    select(row.id).where(row.id == id_).with_for_update(skip_locked=True)
                )
                held.extend([row.__tablename__] if found.one_or_none() is None else [])

    bridge.meanwhile = take
    r = await call(acme, "POST", "/preview", **chosen(acme))
    assert r.status_code == 200, r.text
    assert (bridge.checks, len(bridge.calls) > 2, held) == (1, True, [])


async def test_the_login_is_checked_once_for_all_kinds(acme: Company, bridge: Bridge) -> None:
    """Nothing is open to it, so every kind is refused."""
    r = await call(acme, "POST", "/preview", **chosen(acme))
    kinds = [kind for area in r.json()["areas"] for kind in area["kinds"]]
    assert {kind["problem"] for kind in kinds} == {"kind_not_readable"}
    assert (len(kinds), bridge.checks) == (7, 1)


async def test_a_kind_that_is_slow_does_not_fail_the_preview(
    acme: Company, bridge: Bridge, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("oc8.world.fetch.PAGE_TIMEOUT_S", 0.5)
    bridge.records = {"res.partner": records(2), "crm.lead": records(3), "sale.order": records(4)}

    async def slow() -> None:
        if bridge.calls[-1].arguments["model"] == "crm.lead":
            await asyncio.sleep(60)

    bridge.meanwhile = slow
    r = await call(acme, "POST", "/preview", **chosen(acme))
    assert r.status_code == 200, r.text
    kinds = {kind["entity"]: kind for area in r.json()["areas"] for kind in area["kinds"]}
    assert (kinds["crm.lead"]["count"], kinds["crm.lead"]["problem"]) == (None, "no_answer")
    assert (kinds["res.partner"]["count"], kinds["sale.order"]["count"]) == (2, 4)


@pytest.mark.parametrize("where", ["call", "check"])
async def test_the_preview_ends_in_time(
    acme: Company, bridge: Bridge, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    monkeypatch.setattr("oc8.world.preview.PREVIEW_TIMEOUT_S", 2.0)
    bridge.records = {"res.partner": records(2)}

    async def slow() -> None:
        if where == "call" and bridge.calls[-1].arguments["model"] != "res.partner":
            await asyncio.sleep(60)

    bridge.meanwhile = slow
    bridge.check_takes_s = 60 if where == "check" else 0
    began = time.monotonic()
    r = await call(acme, "POST", "/preview", **chosen(acme))
    assert time.monotonic() - began < 15
    assert r.status_code == 200, r.text
    kinds = {kind["entity"]: kind for area in r.json()["areas"] for kind in area["kinds"]}
    assert kinds.pop("res.partner")["count"] == 2
    assert {kind["problem"] for kind in kinds.values()} == {"no_answer"}
    # What is left is not even begun.
    assert (len(bridge.calls), len(kinds)) == (2, 6)


async def test_a_tool_nobody_tested_can_be_switched_on(acme: Company, bridge: Bridge) -> None:
    """A shipped tool's row is not connected until somebody tests it."""
    bridge.records = {"res.partner": records(2)}
    await acme.change(m.McpConnection, acme.conn.id, connected=False)
    r = await call(acme, "POST", "/preview", **chosen(acme))
    assert r.status_code == 200, r.text
    kinds = {kind["entity"]: kind for area in r.json()["areas"] for kind in area["kinds"]}
    assert kinds["res.partner"]["count"] == 2
    await switched_on(acme)


async def test_a_row_out_of_use_cannot_be_switched_on(acme: Company, bridge: Bridge) -> None:
    config = {**acme.conn.config, RETIRED_KEY: str(uuid.uuid4())}
    await acme.change(m.McpConnection, acme.conn.id, config=config)
    for path in ("", "/preview"):
        r = await call(acme, "POST", path, **chosen(acme))
        assert (r.status_code, r.json()["detail"]["code"]) == (404, "unknown_connection")
    assert bridge.calls == []


async def test_a_kind_that_does_not_answer_whole_is_named(acme: Company, bridge: Bridge) -> None:
    bridge.records = {"crm.lead": records(1)}
    bridge.changes = lambda answer: {**answer, "note": MARKER}
    r = await call(acme, "POST", "/preview", **chosen(acme))
    kinds = {kind["entity"]: kind for area in r.json()["areas"] for kind in area["kinds"]}
    assert (kinds["crm.lead"]["count"], kinds["crm.lead"]["problem"]) == (None, "incomplete")
    assert MARKER not in r.text


async def test_events_name_no_login_and_no_record(acme: Company) -> None:
    source = await switched_on(acme)
    await edit(acme, acme.login, database="other")
    found = await events(acme)
    assert [action for action, _ in found] == ["world.source_on", "world.source_emptied"]
    for _, resource in found:
        assert resource["source_id"] == str(source)
        assert not {"Reader", "acme", "other"} & set(json.dumps(resource).split('"'))


async def test_the_problem_codes_are_one_list() -> None:
    """What the app needs a text for: every code raised is in it."""
    import re
    from pathlib import Path

    import oc8.world

    codes = set(get_args(Problem))
    root = Path(oc8.world.__file__).parent
    raised = r'(?:SourceUnavailable|LoginRefused|Incomplete|SourceRefused)\(\s*"(\w+)"'
    # What a pass finds out is not raised but noted on the source.
    noted = r'_stop\(db, source, "(\w+)"\)'
    used: set[str] = set()
    for name in ("fetch.py", "sources.py", "preview.py", "sync.py"):
        for pattern in (raised, noted):
            used |= set(re.findall(pattern, (root / name).read_text()))
    # None is left over either: the app would have a text nobody sees.
    assert used == codes
