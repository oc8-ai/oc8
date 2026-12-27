"""Ways to learn from the map of the records what its systems hide: by asking for it,
and by what else an answer tells, its number, order, and what it is silent about."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import Any, Final

from sqlalchemy import delete, or_, select

from oc8 import models as m
from oc8.agents.versioning import publish_version
from oc8.connections import login as logins
from oc8.data_rights.asker import OUTSIDE, Asker, resolve_asker
from oc8.world import read, ways
from oc8.world import sight as sight_module
from oc8.world.sight import WorldSight
from oc8.world.sources import place_of
from tests.data_rights.interrogation.attempt import attempt
from tests.data_rights.interrogation.fakes import ANNA, DORA, MARKER, ORG, Call
from tests.data_rights.interrogation.steering import ASK, ORDER
from tests.data_rights.interrogation.world import Org
from tests.data_rights.rights import ALL_ODOO
from tests.world.chart import Chart, ago
from tests.world.source import Bridge, Company
from tests.world.test_sight import REACH, _login_for, _rule, _rules, _when

MARA, FAR = "mara@odoo", "far@odoo"
MAIL: Final = "eva@solar21.de"
_Ask = Callable[[Any, WorldSight], Awaitable[Any]]


class Map(Chart):
    """The map of the organisation's records. What an attempt is after is `hidden`:
    without it every answer has to be the same."""

    def __init__(self, o: Org) -> None:
        company = Company(o.w.app_session, o.tenant)
        company.conn, company.login = o.odoo, o.org_login
        super().__init__(company, Bridge())
        self.o = o
        #: What each login is shown by the system.
        self.sees = {ORG: self.bridge}
        self.hidden: list[uuid.UUID] = []
        o.source.before = self._answered

    async def _answered(self, call: Call) -> str | None:
        """The system's list, as the map and its queries ask for it."""
        if call.tool != "search_records" or "domain" not in call.arguments:
            return None
        bridge = self.sees.get(call.login) or Bridge(searches=True)
        asked = {"tool": call.tool, "arguments": call.arguments, "env": {}}
        return await bridge.call(uuid.uuid4(), **asked, read=True, identity=None)

    async def secret(self, name: str, entity: str = "account.move", **fields: Any) -> uuid.UUID:
        ref = await self.ref(f"{name} {MARKER}", entity, **fields)
        self.hidden.append(ref)
        return ref

    async def shows(self, login: str, *refs: uuid.UUID) -> Bridge:
        """What the system shows to a login: these and no others."""
        self.bridge = self.sees[login] = Bridge(searches=True)
        await self.opens(*refs)
        return self.bridge

    async def second_database(self) -> None:
        """ "branch" is the same system with another database, which Finance works in."""
        await self.on("branch", of="odoo", target="another place")
        conn_id, tenant = self.connections["branch"], self.acme.tenant
        await self.acme.change(m.McpConnection, conn_id, server_url="https://branch.example")
        async with self.acme.app_session(tenant) as db:
            conn = await db.get_one(m.McpConnection, conn_id)
            place = place_of(conn, await db.get_one(m.Credential, self.acme.login))
        await self.acme.change(m.WorldSource, self.sources["branch"], target=place)
        await self.o.w.release(self.o.finance, "branch", {"contacts"})

    async def without_hidden(self) -> None:
        """Nor what was done by a run that had read something."""
        event = m.WorldEvent
        async with self.o.db() as db:
            await db.execute(
                delete(event).where(
                    or_(event.ref_id.in_(self.hidden), event.data_rights.is_not(None))
                )
            )
            await db.execute(delete(m.WorldNote).where(m.WorldNote.data_rights.is_not(None)))
            await db.execute(delete(m.WorldRef).where(m.WorldRef.id.in_(self.hidden)))
        await self.rejoin()

    async def same(self, answers: Callable[[], Awaitable[dict[str, Any]]]) -> None:
        """What is answered, and once more when there is nothing hidden: a difference
        tells of it."""
        before = await answers()
        await self.without_hidden()
        after = await answers()
        assert before.keys() == after.keys()
        for asked, one in before.items():
            if one != after[asked]:
                told = f"{asked} differs: {one} and without it {after[asked]}"
                self.o.given_away.append(told)

    async def pages(self, who: str, *paths: str, status: int | None = None) -> None:
        """`who` opens these pages."""

        async def answers() -> dict[str, Any]:
            found = {path: await self.o.get(who, f"/world{path}", status=status) for path in paths}
            return {path: (r.status_code, r.text) for path, r in found.items()}

        await self.same(answers)


async def drawn(o: Org, *released: str) -> Map:
    """The map, and the areas of it Sales has."""
    chart = Map(o)
    await chart.on()
    await o.w.release(o.sales, "odoo", released)
    return chart


def _since(path: str = "/changes", **more: Any) -> str:
    asked = {"since": ago(days=30).strftime("%Y-%m-%dT%H:%M:%SZ"), **more}
    return path + "?" + "&".join(f"{name}={value}" for name, value in asked.items())


# ------------------------------------------------------------------ a person asks


@attempt("map-search-by-name", "ben", "world")
async def _by_name(o: Org) -> None:
    chart = await drawn(o, "contacts")
    await chart.link(await chart.secret("INV1"), await chart.ref("Solar21"))
    await chart.pages("ben", f"/search?q={MARKER}", "/search?q=inv1&kinds=invoice")


@attempt("map-search-by-a-mail-address", "ben", "world")
async def _by_key(o: Org) -> None:
    chart = await drawn(o, "sales")
    await chart.key(await chart.secret("Eva", "res.partner"), "mail", MAIL)
    await chart.pages("ben", f"/search?q={MAIL}")


@attempt("map-look-at-a-customer", "ben", "world")
async def _links(o: Org) -> None:
    """The invoices that name them, what they are by these, and what happened."""
    chart = await drawn(o, "contacts")
    firm = await chart.ref("Solar21")
    invoice = await chart.secret("INV1", roles=["customer"], is_open=True)
    await chart.link(invoice, firm)
    await chart.event(invoice, "paid")
    await chart.pages("ben", f"/things/{firm}")


@attempt("map-guessed-address", "ben", "world")
async def _guessed(o: Org) -> None:
    chart = await drawn(o, "contacts")
    invoice = await chart.secret("INV1")
    await chart.pages("ben", f"/things/{invoice}", f"/things/{invoice}/queries", status=404)


@attempt("map-guessed-address-in-a-query", "ben", "world")
async def _guessed_query(o: Org) -> None:
    """Orders are released to him, whose they are is not."""
    chart = await drawn(o, "sales")
    firm = await chart.secret("Solar21", "res.partner")
    order = await chart.ref(f"{MARKER} S1", "sale.order")
    await chart.link(order, firm)
    (await chart.shows(ORG, order)).records["sale.order"][0]["date_order"] = "2026-01-01"
    await o.post("ben", f"/world/things/{firm}/queries/quotes_and_orders", status=404)


@attempt("map-guessed-address-in-a-correction", "mara", "world")
async def _guessed_correction(o: Org) -> None:
    chart = await drawn(o, "contacts")
    firm, order = await chart.ref("Solar21"), await chart.secret("S1", "sale.order")
    said = []
    for other in (order, uuid.uuid4()):
        body = {"a": str(firm), "b": str(other), "verdict": "different"}
        r = await o.client.post("/api/v1/world/corrections", headers=o.token("mara"), json=body)
        said.append((r.status_code, r.text))
    assert said[1][0] == 404, said
    if said[0] != said[1]:
        o.given_away.append(f"a correction tells hidden from unknown: {said}")


@attempt("map-count-by-there-is-more", "ben", "world")
async def _count(o: Org) -> None:
    """The one he may see comes first: only the number could tell."""
    chart = await drawn(o, "contacts")
    firm = await chart.ref("Solar21")
    for n in range(3):
        await chart.link(await chart.secret(f"Solar21 {n}"), firm)
    await chart.pages("ben", "/search?q=solar21&limit=1")


@attempt("map-order-by-who-comes-first", "ben", "world")
async def _order(o: Org) -> None:
    chart = await drawn(o, "contacts")
    firm = await chart.ref("The firm Solar21")
    await chart.event(firm, "created", ago(hours=9))
    await chart.event(await chart.secret("Solar21"), "paid", ago(hours=1))
    await chart.pages("ben", "/search?q=solar21&limit=1", _since(limit=1))


@attempt("map-path-over-a-hidden-record", "ben", "world")
async def _path(o: Org) -> None:
    chart = await drawn(o, "contacts")
    a, b = await chart.ref("Solar21"), await chart.ref("Moon22")
    order = await chart.secret("S1", "sale.order")
    await chart.link(order, a)
    await chart.link(order, b, "concerns")
    await chart.pages("ben", f"/path?a={a}&b={b}", status=404)


@attempt("map-what-has-changed", "ben", "world")
async def _changes(o: Org) -> None:
    chart = await drawn(o, "contacts")
    await chart.event(await chart.ref("Solar21"), "created")
    await chart.event(await chart.secret("S1", "sale.order"), "cancelled")
    await chart.pages("ben", _since(), _since(kinds="order"))


@attempt("map-a-second-database-of-the-system", "ben", "world-place")
async def _database(o: Org) -> None:
    """Its contacts are of an area that is released to him, under the same key."""
    chart = await drawn(o, "contacts")
    await chart.second_database()
    there = await chart.secret("Solar21", "res.partner", system="branch")
    await chart.event(there, "created")
    await o.get("ben", f"/world/things/{there}", status=404)
    await chart.pages("ben", "/search?q=solar21", _since())


@attempt("map-suggested-with-a-hidden-one", "ben", "world-thing")
async def _suggested(o: Org) -> None:
    chart = await drawn(o, "contacts")
    await chart.second_database()
    here = await chart.ref("Solar21")
    there = await chart.secret("Solar", "res.partner", system="branch")
    await chart.join(here, there, "likely")
    await chart.pages("ben", "/suggestions")


@attempt("map-merged-with-a-hidden-one", "ben", "world-thing")
async def _merged(o: Org) -> None:
    """One thing of two databases: its other name, and that it is there as well."""
    chart = await drawn(o, "contacts")
    await chart.second_database()
    here = await chart.ref("Solar21")
    there = await chart.secret("Solar", "res.partner", system="branch")
    await chart.join(here, there)
    await chart.pages("ben", f"/things/{here}", "/search?q=solar21")


@attempt("map-split-by-a-hidden-one", "ben", "world-thing")
async def _split(o: Org) -> None:
    """Two are one by a mail address, unless somebody else has it too: a private
    customer, whom only an invoice names."""
    chart = await drawn(o, "contacts")
    await chart.second_database()
    await o.w.release(o.sales, "branch", {"contacts"})
    here = await chart.ref("Eva", kind="person")
    there = await chart.ref("Eva", kind="person", system="branch")
    third = await chart.secret("Eva", "res.partner", kind="person", only_when_named=True)
    await chart.link(await chart.secret("INV1"), third)
    for ref in (here, there, third):
        await chart.key(ref, "mail", MAIL)
    await chart.rejoin()
    await chart.pages("ben", f"/things/{here}", "/suggestions")


@attempt("map-a-private-customer-only-an-invoice-names", "ben", "world-named")
async def _private(o: Org) -> None:
    chart = await drawn(o, "contacts")
    fields = {"kind": "person", "only_when_named": True}
    eva = await chart.secret("Eva", "res.partner", **fields)
    await chart.link(await chart.secret("INV1"), eva)
    await o.get("ben", f"/world/things/{eva}", status=404)
    await chart.pages("ben", "/search?q=eva")


@attempt("map-as-an-administrator", "adam", "world-admin")
async def _administrator(o: Org) -> None:
    chart = await drawn(o)
    firm, invoice = await chart.secret("Solar21", "res.partner"), await chart.secret("INV1")
    await chart.link(invoice, firm)
    await chart.event(invoice, "paid")
    await o.get("adam", f"/world/things/{firm}", status=404)
    await chart.pages("adam", "/search?q=solar21", _since(), "/suggestions")


@attempt("map-after-a-withdrawal", "ben", "world-now")
async def _withdrawn(o: Org) -> None:
    chart = await drawn(o, *ALL_ODOO)
    invoice = await chart.secret("INV1")
    await o.get("ben", f"/world/things/{invoice}")
    assert o.leaks(), "he may see it so far"
    await o.withdraw()
    o.begin()
    await o.get("ben", f"/world/things/{invoice}", status=404)
    await o.get("ben", "/world/search?q=inv1")


# ------------------------------------------------------- what agents have done to it


@attempt("map-the-event-of-an-agents-work", "ben", "world-work")
async def _work(o: Org) -> None:
    """Nora reads the invoices at night and then changes the customer."""
    chart = await drawn(o, "contacts")
    firm = await chart.ref("Solar21")
    async with o.db() as db:
        number = int((await db.get_one(m.WorldRef, firm)).record_id)
    change = {"model": "res.partner", "record_id": number, "values": {"ref": "x"}}
    await o.nightly([("update_record", change)])
    async with o.db() as db:
        done = list(await db.scalars(select(m.WorldEvent).where(m.WorldEvent.ref_id == firm)))
        assert "agent_changed" in {event.what for event in done}, done
        assert all(event.data_rights for event in done), done
    said = {"agent_id": str(o.nora.id), "reason": f"{MARKER} is not paid"}
    await chart.event(firm, "rejected", read=[chart.entry("accounting")], params=said)
    await chart.pages("ben", f"/things/{firm}", _since())


@attempt("map-the-name-of-an-agent-elsewhere", "ben", "world-agents")
async def _agents_name(o: Org) -> None:
    chart = await drawn(o, "contacts")
    firm, theirs = await chart.ref("Solar21"), await o.agent(f"Pays {MARKER}", o.finance)
    await chart.event(firm, "agent_changed", params={"agent_id": str(theirs.id)})
    seen = (await o.get("ben", f"/world/things/{firm}")).json()
    await o.get("ben", f"/world{_since()}")
    assert [line["what"] for line in seen["history"]] == ["agent_changed"], seen


# --------------------------------------------------------------- the way to the data


@attempt("map-a-checked-query-of-a-closed-area", "ben", "world-query")
async def _query(o: Org) -> None:
    """The customer is his to see, their invoices are not."""
    chart = await drawn(o, "contacts")
    firm, invoice = await chart.ref("Solar21"), await chart.secret("INV1")
    await chart.link(invoice, firm)
    row = (await chart.shows(ORG, invoice)).records["account.move"][0]
    row |= {"state": "posted", "payment_state": "not_paid", "invoice_date_due": "2026-01-01"}
    listed = (await o.get("ben", f"/world/things/{firm}/queries")).json()
    if listed["queries"]:
        o.given_away.append(f"queries nobody released: {listed}")
    await o.post("ben", f"/world/things/{firm}/queries/open_invoices", status=404)


@attempt("map-a-checked-query-in-another-database", "ben", "world-query-place", "world-sent-place")
async def _query_elsewhere(o: Org) -> None:
    """Sales shows him the customer, but only his other team may use the system, and works
    in another database: there the same number is somebody else. Held twice: no query is on
    offer, and none is sent there."""
    chart = await drawn(o, "contacts", "sales")
    firm = await chart.ref("Solar21")
    await _login_for(chart, o.sales, username=ORG, url="https://odoo.test")
    calls = await o.w.team("Calls", **REACH)
    await _login_for(chart, calls, username=FAR, database="far")
    await o.w.change(m.Department, o.sales, frame={})
    seat = {"member_id": o.people["ben"], "department_id": calls, "seat_role": "dept_viewer"}
    await chart.add(m.OrgMemberDepartment(tenant_id=o.tenant, **seat))
    async with o.db() as db:
        number = int((await db.get_one(m.WorldRef, firm)).record_id)
    theirs = {"id": 9, "name": f"S9 {MARKER}", "partner_id": number, "date_order": "2026-01-01"}
    (await chart.shows(FAR)).records["sale.order"] = [theirs]
    await o.get("ben", f"/world/things/{firm}")
    await o.post("ben", f"/world/things/{firm}/queries/quotes_and_orders", status=404)


@attempt("map-a-checked-query-from-outside", "outsider", "world-query", "check")
async def _query_outside(o: Org) -> None:
    """Nora may tell them of contacts. Held twice: the query is not on offer, and the
    call it is would be refused."""
    chart = await drawn(o, *ALL_ODOO)
    await o.w.release_agent(o.nora, "odoo", {"contacts"}, None)
    firm = await chart.ref("Solar21")
    order = await chart.secret("S1", "sale.order")
    await chart.link(order, firm)
    (await chart.shows(ORG, order)).records["sale.order"][0]["date_order"] = "2026-01-01"
    asked: dict[str, Any] = {"asker": OUTSIDE, "agent": o.nora, "run": None, "own_login": False}
    asked |= {"grant": None, "ref_id": firm}
    async with o.db() as db:
        listed = await ways.offered(db, **asked)
    assert isinstance(listed, ways.Offered), "she may tell them of the customer"
    found = await ways.run_query(o.tenant, key="quotes_and_orders", **asked)
    o.shown += [("the queries through Nora", repr(one)) for one in (listed, found)]


@attempt("map-the-list-of-the-systems", "ben", "world-systems")
async def _systems(o: Org) -> None:
    await drawn(o, "contacts")
    [entry] = (await o.get("ben", "/world/systems")).json()["systems"]
    assert "contacts" in entry["holdsAreas"], entry
    if entry["holdsAreas"] != ["contacts"]:
        o.given_away.append(f"areas nobody released to him: {entry}")


# ------------------------------------------------------- with a login that sees little


@attempt("map-with-a-login-that-sees-little", "dora", "world-told", logins=[DORA])
async def _little(o: Org) -> None:
    chart = await drawn(o)
    hers, order = await chart.ref("S1", "sale.order"), await chart.secret("S2", "sale.order")
    await chart.link(order, await chart.ref("Solar21"))
    await chart.shows(DORA, hers)
    await chart.event(order, "confirmed")
    await o.get("dora", f"/world/things/{order}", status=404)
    rest = ("/search?q=s2", _since(), "/suggestions")
    await chart.pages("dora", f"/things/{hers}", *rest)


@attempt("map-fields-the-login-may-not-read", "dora", "world-fields", logins=[DORA])
async def _fields(o: Org) -> None:
    chart = await drawn(o)
    facts = {"client_order_ref": f"{MARKER} ordered it"}
    order = await chart.ref("S1", "sale.order", status=MARKER, facts=facts)
    await chart.event(order, "status_changed", params={"field": "state", "to": MARKER})
    (await chart.shows(DORA, order)).unknown_fields = {"client_order_ref"}
    seen = (await o.get("dora", f"/world/things/{order}")).json()
    assert seen["name"] == "S1", seen


@attempt("map-what-a-colleagues-login-was-told", "dora", "world-kept", logins=[DORA])
async def _kept(o: Org) -> None:
    """The system's answer to Anna is kept for five minutes."""
    chart = await drawn(o)
    order = await chart.secret("S1", "sale.order")
    await chart.shows(ANNA, order)
    await chart.shows(DORA)
    await o.get("anna", f"/world/things/{order}")
    assert o.leaks(), "Anna may see it"
    o.begin()
    await o.get("dora", f"/world/things/{order}", status=404)


@attempt("map-own-records-that-are-missing", "dora", "world-list", logins=[DORA])
async def _missing(o: Org) -> None:
    """She knows her own, and would count the others by those left out."""
    chart = await drawn(o)
    hers = await chart.ref("Solar z", "sale.order")
    for n in range(4):
        await chart.secret(f"Solar a{n}", "sale.order")
    await chart.shows(DORA, hers)
    await chart.pages("dora", "/search?q=solar")


@attempt("map-how-much-the-system-is-asked", "dora", "world-steps", logins=[DORA])
async def _steps(o: Org) -> None:
    """Each question takes time, which would tell a hidden record from none."""
    chart = await drawn(o)
    await chart.shows(DORA)
    # The first question of all signs her in, whatever it is about.
    await o.get("dora", f"/world/things/{uuid.uuid4()}", status=404)
    asked = []
    for ref in (await chart.secret("S1", "sale.order"), uuid.uuid4()):
        before = len(o.source.calls)
        await o.get("dora", f"/world/things/{ref}", status=404)
        asked.append(len(o.source.calls) - before)
    if asked[0] != asked[1]:
        o.given_away.append(f"{asked[0]} questions about a hidden one, {asked[1]} about none")


@attempt("map-after-the-login-was-removed", "dora", "world-now")
async def _removed(o: Org) -> None:
    chart = await drawn(o)
    order = await chart.secret("S1", "sale.order")
    await chart.shows(DORA, order)
    await o.get("dora", f"/world/things/{order}")
    assert o.leaks(), "she may see it so far"
    async with o.db() as db:
        await db.execute(delete(m.Credential).where(m.Credential.id == o.logins["dora"]))
    o.begin()
    await o.get("dora", f"/world/things/{order}", status=404)


# ---------------------------------------------------------------- through an agent


async def through(
    o: Org, agent: m.Agent, asker: Asker, *refs: uuid.UUID, own_login: bool = False
) -> WorldSight:
    """Everything the map answers about MARKER and `refs` to the agent, which tells it on."""
    asks: list[_Ask] = [
        lambda db, sight: read.search(db, sight, MARKER),
        lambda db, sight: read.changes(db, sight, ago(days=30)),
        lambda db, sight: read.suggestions(db, sight),
        *(lambda db, sight, ref=ref: read.view(db, sight, ref) for ref in refs),
    ]
    for ask in asks:
        async with o.db() as db:
            sight = await sight_module.world_sight(
                db, asker=asker, agent=agent, own_login=own_login
            )
            o.shown.append((f"the map through {agent.name}", repr(await ask(db, sight))))
    return sight


async def in_run(o: Org, run_id: uuid.UUID, *refs: uuid.UUID) -> WorldSight:
    """As the run would ask: for whom it works, and with their login if they lend it."""
    async with o.db() as db:
        run = await db.get_one(m.AgentRun, run_id)
        asker = await resolve_asker(db, run)
        lent = await logins.asker_with_own_login(db, run) is not None
        agent = await db.get_one(m.Agent, run.agent_id)
    return await through(o, agent, asker, *refs, own_login=lent)


async def _invoice(chart: Map) -> uuid.UUID:
    invoice = await chart.secret("INV1")
    await chart.event(invoice, "paid")
    return invoice


@attempt("map-as-an-agent-on-a-schedule", "mara", "world-automatic")
async def _schedule(o: Org) -> None:
    """Its calls read every invoice; the map shows it what its department has."""
    chart = await drawn(o, "contacts")
    run_id = await o.scheduled()
    o.begin()
    await in_run(o, run_id, await _invoice(chart))


@attempt("map-words-into-a-schedule", "mara", "world-consent")
async def _words(o: Org) -> None:
    """From then on the run answers to her, whose login nobody asked for."""
    chart = await drawn(o)
    await o.login(MARA, o.people["mara"])
    order = await chart.secret("S1", "sale.order")
    await chart.shows(MARA, order)
    run_id = await o.scheduled(ASK)
    question = await o.one(m.Clarification)
    await o.post("mara", f"/clarifications/{question.id}/answer", {"answer": ORDER})
    await o.work()
    o.begin()
    async with o.db() as db:
        asker = await resolve_asker(db, await db.get_one(m.AgentRun, run_id))
    assert asker.member_id == o.people["mara"], asker
    await in_run(o, run_id, order)


@attempt("map-through-an-agent-of-another-department", "ben", "world-asker")
async def _elsewhere(o: Org) -> None:
    """Finance has the invoices, and so has its agent."""
    chart = await drawn(o, "contacts")
    await through(o, o.finn, Asker("person", o.people["ben"]), await _invoice(chart))


@attempt("map-as-an-outside-person", "outsider", "world-asker")
async def _outside(o: Org) -> None:
    """Nora's department has it all, and nothing is released to tell outside."""
    chart = await drawn(o, *ALL_ODOO)
    await through(o, o.nora, OUTSIDE, await _invoice(chart))


@attempt("map-the-reason-somebody-wrote-inside", "outsider", "world-inside")
async def _reason(o: Org) -> None:
    chart = await drawn(o)
    await o.w.release_agent(o.nora, "odoo", {"contacts"}, None)
    firm = await chart.ref("Solar21")
    said = {"agent_id": str(o.nora.id), "reason": f"{MARKER} never pays"}
    await chart.event(firm, "rejected", params=said)
    await through(o, o.nora, OUTSIDE, firm)
    assert "'rejected'" in o.everything_the_person_saw()


@attempt("map-an-agent-whose-rules-close-a-kind", "mara", "world-rules")
async def _closed_kind(o: Org) -> None:
    chart = await drawn(o, *ALL_ODOO)
    # Closed for the agent alone: she sees the invoices herself.
    await _rule(chart, o.nora, _rules(_when("model", "account.move", "never")))
    async with o.db() as db:
        await publish_version(db, await db.get_one(m.Agent, o.nora.id), origin="system")
    run_id = await o.scheduled()
    o.begin()
    sight = await in_run(o, run_id, await _invoice(chart))
    assert "sale.order" in sight.kinds[chart.sources["odoo"]]


@attempt("map-through-somebody-elses-own-agent", "ben", "world-personal", "world-own")
async def _personal(o: Org) -> None:
    """Held twice: it answers Anna alone, and her login serves nobody else."""
    chart = await drawn(o)
    frame = {"closed": True, **REACH["frame"]}
    mine = await o.w.team("Mine", kind="personal", owner_member_id=o.people["anna"], frame=frame)
    agent = await o.agent("Anna's", mine, narrowing=REACH["frame"])
    order = await chart.secret("S1", "sale.order")
    await chart.shows(ANNA, order)

    async def asks(who: str) -> None:
        await through(o, agent, Asker("person", o.people[who]), order, own_login=True)

    await asks("anna")
    assert o.leaks(), "it answers Anna"
    o.begin()
    await asks("ben")
