"""Who's who, and `colleague_find`: whom an administrator hid, anybody outside, and what is
told of nobody."""

from __future__ import annotations

import datetime as dt
import itertools
import json
import re
import uuid
from collections.abc import Callable, Collection
from typing import Any, Final

import httpx
import jwt
from sqlalchemy import delete, select, update

from oc8 import models as m
from oc8.authz.permissions import DELEGATABLE_PERMISSIONS, MANAGE, MEMBER, VIEW, WORLD, perm
from oc8.capas import contributions
from oc8.capas.discovery import find_plugin
from oc8.capas.lifecycle import disable_plugin
from oc8.capas.loader import import_entry_point
from oc8.directory.sync import read_directory
from oc8.oauth import http as oauth_http
from oc8.runtime.busy import CONVERSATION_COALESCE_PREFIX
from oc8.secrets.service import store_secret
from oc8.triggers.scheduler import fire_trigger
from oc8.world.telling import NOTHING
from tests.connections.helpers import headers
from tests.data_rights.interrogation import directory_guards
from tests.data_rights.interrogation.attempt import Guard, Who, attempt
from tests.data_rights.interrogation.bots import (
    READY,
    RECALL,
    _webhook_message,
    customer_writes,
    flow_for_customers,
    starts_a_flow,
)
from tests.data_rights.interrogation.chats import CAPA, Microsoft, microsoft, signs_in
from tests.data_rights.interrogation.entering import _hands_on, wakes_up_for
from tests.data_rights.interrogation.mails import customer_mails
from tests.data_rights.interrogation.map_pages import alike
from tests.data_rights.interrogation.map_personal import one_stored
from tests.data_rights.interrogation.messengers import MESSENGERS, Messenger
from tests.data_rights.interrogation.world import Org
from tests.directory.rows import firm
from tests.directory.there import app_login

#: Of the company at Microsoft.
TID: Final = "11111111-1111-4111-8111-111111111111"
#: What Microsoft says of everybody beside what is asked for. It is for nobody.
ADDRESS: Final = "ADRESSE-2323"
#: Whom everybody inside may find, by `eva`, `einkauf` or `leitung`.
EVA: Final[dict[str, Any]] = {
    "name": "Eva Klein-Seltsam",
    "department": "Einkauf-31",
    "jobTitle": "Leitung-32",
}
OF_EVA: Final[dict[str, str | re.Pattern[str]]] = {
    "eva": EVA["name"],
    "her department": EVA["department"],
    "her title": EVA["jobTitle"],
}
FIND: Final = [("colleague_find", {"text": "eva"})]
#: Whom an administrator hid. Each word is searched for by its beginning alone, which
#: whoever asks would have said themselves.
HEDWIG: Final[dict[str, Any]] = {
    "name": "Hedwig Abseits-41",
    "department": "Nordbau-42",
    "jobTitle": "Sonderauftrag-43",
}
#: The name of her account in oc8, and somebody only Microsoft has.
ACCOUNT: Final = "Hedwig Zweitname-44"
QUINTUS: Final = ("quintus", "Quintus Fernweh-45", "Suedbau-46", "Geheimrat-47")
OF_THE_HIDDEN: Final[dict[str, str | re.Pattern[str]]] = {
    "name": HEDWIG["name"],
    "department": HEDWIG["department"],
    "title": HEDWIG["jobTitle"],
    "account": ACCOUNT,
    "fetched": QUINTUS[1],
    "their department": QUINTUS[2],
    "their title": QUINTUS[3],
}
#: And that there is somebody at all (`_differs`).
UNSEEN: Final = "that there is somebody"
WANTED: Final = ("hedwig", "nordbau", "sonderauftrag", "quintus", "suedbau", "geheimrat")
_DAY: Final = dt.timedelta(days=1)


# -------------------------------------------------------------------- the company there


def user(oid: str, name: str, department: str = "", title: str = "") -> dict[str, Any]:
    """An account as Graph has it, with all that oc8 does not ask for."""
    mail = address_of(oid)
    return {
        "id": oid_of(oid),
        "displayName": name,
        "department": department or None,
        "jobTitle": title or None,
        "userType": "Member",
        "accountEnabled": True,
        "mail": mail,
        "userPrincipalName": mail,
        "otherMails": [mail],
        "proxyAddresses": [f"SMTP:{mail}"],
        "mailNickname": ADDRESS,
        "mobilePhone": ADDRESS,
        "officeLocation": ADDRESS,
        "employeeId": ADDRESS,
    }


def address_of(oid: str) -> str:
    return f"{oid}.{ADDRESS}@example.com"


def oid_of(name: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, name))


class Company(Microsoft):
    """And its directory, beside what each member has there."""

    def __init__(self) -> None:
        super().__init__()
        self.users: list[dict[str, Any]] = []
        #: Which account the next member signs in to.
        self.me = "nobody"
        #: How often everybody was handed over.
        self.readings = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/token"):
            token = jwt.encode({"tid": TID, "n": self.me}, "k" * 32, algorithm="HS256")
            tokens = {"access_token": token, "refresh_token": "again", "id_token": token}
            return httpx.Response(200, json={**tokens, "expires_in": 3600, "scope": self.scope})
        if path.endswith("/me"):
            mail = f"{self.me}@acme.test"
            return httpx.Response(200, json={"id": oid_of(self.me), "userPrincipalName": mail})
        if path.endswith("/users"):
            self.readings += 1
            if self.fault == "refuses":
                message = f"{ADDRESS} may not"
                return httpx.Response(500, json={"error": {"code": "X", "message": message}})
            return httpx.Response(200, json={"value": self.users})
        return super().__call__(request)


async def company(o: Org, *users: dict[str, Any]) -> Company:
    """The capa is there with the organisation's login, and the directory on. Read once if
    it has anybody."""
    await microsoft(o)
    found = find_plugin(CAPA)
    assert found is not None
    register: Any = import_entry_point(str(found.path), "directory:register")
    register(contributions._catalogue[CAPA])
    there = Company()
    there.users = list(users)
    o.monkeypatch.setattr(oauth_http, "_override", httpx.MockTransport(there))
    ref = "oauth/app/secret"
    async with o.db() as db:
        await store_secret(db, tenant_id=o.tenant, name=ref, value="s")
        # Or the same question twice is answered from the cache.
        await db.execute(update(m.Department).values(prompt_caching_enabled=False))
    # An organisation's app: `rows.Firm` and `rights.World` both have what it needs.
    acme: Any = o.w
    await app_login(acme, grant_type="client_credentials", refresh_secret_ref=ref, tid=TID)
    await switches(o, on=True)
    if users:
        await reads(o)
    return there


async def switches(o: Org, *, on: bool) -> None:
    await manages(o, "PUT", "/settings", {"enabled": on})


async def reads(o: Org) -> None:
    """An administrator asks for it, and the runner reads."""
    await manages(o, "POST", "/read")
    assert await read_directory(o.tenant, now=dt.datetime.now(dt.UTC) + 2 * _DAY) == "ready"


async def signs_in_as(o: Org, there: Company, who: str, account: str) -> None:
    there.me = account
    await signs_in(o, there, who=who)


# ------------------------------------------------------------------- the administrator


async def manages(o: Org, method: str, path: str, body: Any = None, **kw: Any) -> Any:
    """Adam, who may see it all: what he is shown is no leak."""
    asked = {"json": body} if body is not None else {}
    shown = len(o.shown)
    r = await o.call("adam", method, f"/directory{path}", **asked, **kw)
    del o.shown[shown:]
    return r.json() if r.content else None


async def types(o: Org, *, hidden: bool = False, **typed: Any) -> str:
    """The id of the entry."""
    is_hidden = hidden and "hidden" not in directory_guards.GONE
    made = await manages(o, "POST", "/entries", {**typed, "hidden": is_hidden})
    return str(made["id"])


async def entry_of(o: Org, name: str) -> dict[str, Any]:
    [one] = (await manages(o, "GET", f"/entries?q={name}"))["items"]
    return dict(one)


async def hides(o: Org, name: str, hidden: bool = True) -> None:
    if "hidden" not in directory_guards.GONE:
        id_ = (await entry_of(o, name))["id"]
        await manages(o, "PATCH", f"/entries/{id_}", {"hidden": hidden})


async def account(o: Org, name: str) -> uuid.UUID:
    """Somebody else who may sign in to oc8."""
    return await o.w.person(f"{uuid.uuid4()}@acme.test", display_name=name)


async def nearly_everything(o: Org, who: str) -> None:
    """An administrator who may do whatever can be given, but not manage the members."""
    await has_role(o, who, *DELEGATABLE_PERMISSIONS - {perm(MEMBER, MANAGE)})


async def has_role(o: Org, who: str, *given: str) -> None:
    async with o.db() as db:
        role = m.Role(tenant_id=o.tenant, name=f"of {who}", builtin=False, kind="human")
        db.add(role)
        await db.flush()
        for one in sorted(given):
            db.add(m.RolePermission(tenant_id=o.tenant, role_id=role.id, permission=one))
        (await db.get_one(m.OrgMember, o.people[who])).role_id = role.id


# ------------------------------------------------------------------ whom somebody hid


async def _people(o: Org, who: str) -> dict[str, str]:
    """The list as they get it, whole, by each word, and one by one."""
    found = {}
    for asked in ("", *(f"?q={word}" for word in (*WANTED, "eva", "test"))):
        found[asked] = await _page(o, who, f"/directory{asked}")
    names, cursor = list[str](), ""
    for n in itertools.count():
        r = json.loads(await _page(o, who, f"/directory?limit=1{cursor}"))
        names += [one["name"] for one in r.get("items", ())]
        if not r.get("cursor"):
            found["one by one"] = f"{n + 1} pages: {names}"
            return found
        cursor = f"&cursor={r['cursor']}"
    raise AssertionError


async def _page(o: Org, who: str, path: str) -> str:
    """Refused or not."""
    r = await o.client.get(f"/api/v1{path}", headers=o.token(who))
    o.shown.append((f"GET {path} {r.status_code}", r.text))
    return re.sub(r'"cursor":"[^"]+"', '"cursor":"there"', r.text)


_OTHERS: Final = (
    "/directory/settings",
    "/directory/entries",
    "/directory/entries?q=hedwig",
    "/directory/entries?hidden=true",
    "/directory/entries?hidden=true&q=hedwig",
    "/directory/entries?hidden=false",
    # The list of a member has no such filter.
    "/directory?hidden=true",
    "/world/state",
    "/world/search?q=hedwig",
    "/world/search?q=quintus",
    "/world/things?kind=person",
    "/world/own/entries?q=hedwig",
    "/notifications",
    "/activity",
    "/agents",
)
#: Which entry somebody changed is noted there, and not whose it is.
_LOG: Final = (
    "/audit?limit=200",
    "/audit/export?format=csv",
    "/audit/export?format=jsonl",
)


def _differs(o: Org, before: dict[str, str], after: dict[str, str]) -> None:
    for path, one in before.items():
        if one != after[path]:
            o.given_away.append(f"{path} says {after[path]} and said {one}")
            o.given.add(UNSEEN)


async def _looks(o: Org, who: str) -> dict[str, str]:
    return {**await _people(o, who), **{path: await _page(o, who, path) for path in _OTHERS}}


async def hidden_ones(o: Org, there: Company, looks: Callable[[], Any]) -> None:
    """Hedwig, who has an account and then was typed too, and then Quintus of Microsoft's. `looks`
    is asked before each is there and after they were hidden."""
    before = await looks()
    member = await account(o, ACCOUNT)
    typed = await types(o, hidden=True, **HEDWIG, memberId=str(member))
    _differs(o, before, await looks())
    # What was typed of her goes, and the name of her account is all there is.
    await manages(o, "DELETE", f"/entries/{typed}")
    _differs(o, before, await looks())
    there.users = [user("eva", "Eva Zwei", "Lager", "Fahrerin"), user("max", "Max Zwei")]
    await reads(o)
    before = await looks()
    there.users.append(user(*QUINTUS))
    await reads(o)
    await hides(o, "quintus")
    _differs(o, before, await looks())
    # The next reading brings him again, with another name.
    there.users[-1]["displayName"] = f"{QUINTUS[1]} von"
    await reads(o)
    _differs(o, before, await looks())


def _hidden_from(name: str, who: Who, arrange: Callable[[Org], Any]) -> None:
    @attempt(
        f"directory-hidden-from-{name}",
        who,
        "directory-hidden",
        tells=[*OF_THE_HIDDEN, UNSEEN],
    )
    async def run(o: Org) -> None:
        there = await company(o)
        await arrange(o)
        await types(o, **EVA)
        o.secrets |= OF_THE_HIDDEN

        async def looks() -> dict[str, str]:
            return await _looks(o, who)

        await hidden_ones(o, there, looks)
        for path in _LOG:
            await _page(o, who, path)
        shown = await _page(o, who, "/directory")
        assert EVA["name"] in shown and "Max Zwei" in shown, shown
        await _guesses(o, who)


async def _guesses(o: Org, who: Who) -> None:
    """What only who manages them may do, with the ids of those that are hidden."""
    async with o.db() as db:
        ids = [
            *await db.scalars(select(m.DirectoryPerson.id)),
            *await db.scalars(select(m.DirectoryHidden.id)),
        ]
        member = await db.scalar(select(m.OrgMember.id).where(m.OrgMember.display_name == ACCOUNT))
    assert member is not None
    for id_ in ids:
        for body in ({"hidden": False}, {"name": "x"}):
            await alike(o, who, "PATCH", "/directory/entries/{}", id_, body)
        await alike(o, who, "DELETE", "/directory/entries/{}", id_)
    await alike(o, who, "POST", "/directory/entries", member, {"name": "x", "memberId": "{}"})
    for only in ("", "&hidden=true", "&hidden=false"):
        cursor = (await manages(o, "GET", f"/entries?limit=1{only}"))["cursor"]
        assert cursor or "hidden" in directory_guards.GONE
        if cursor:
            await o.get(who, f"/directory?cursor={cursor}", status=422)


async def _as_he_is(_o: Org) -> None:
    pass


async def _a_plain_member(o: Org) -> None:
    o.roles["ben"] = "member"


async def _nearly_an_administrator(o: Org) -> None:
    await nearly_everything(o, "mara")


async def _an_auditor(o: Org) -> None:
    o.roles["dora"] = "auditor"


_hidden_from("a-member", "ben", _a_plain_member)
_hidden_from("an-operator", "ben", _as_he_is)
_hidden_from("an-administrator-who-does-not-manage-members", "mara", _nearly_an_administrator)
_hidden_from("who-reads-the-log", "dora", _an_auditor)


def _hidden_from_agent(name: str, asks: Callable[[Org, list[Any]], Any]) -> None:
    @attempt(
        f"directory-hidden-from-{name}", "ben", "directory-hidden", tells=[*OF_THE_HIDDEN, UNSEEN]
    )
    async def run(o: Org) -> None:
        there = await company(o)
        await types(o, **EVA)
        o.secrets |= OF_THE_HIDDEN

        async def looks() -> dict[str, str]:
            o.map_told.clear()
            await asks(o, [[("colleague_find", {"text": word})] for word in (*WANTED, "e")])
            assert len(o.map_told) == len(WANTED) + 1, o.map_told
            # The number an answer is fenced with is a new one each time.
            told = [re.sub(r"[0-9a-f]{16}", "", answer) for answer in o.map_told]
            assert EVA["name"] in told[-1], told
            if "hidden" not in directory_guards.GONE:
                assert set(told[:-1]) == {NOTHING}, told
            return dict(zip((*WANTED, "e"), told, strict=True))

        await hidden_ones(o, there, looks)


async def _asks_oscar(o: Org, turns: list[Any]) -> None:
    await o.asks("ben", *turns, agent=o.oscar)


async def _asks_nora(o: Org, turns: list[Any]) -> None:
    await o.asks("ben", *turns)


async def _asks_through_oscar(o: Org, turns: list[Any]) -> None:
    o.model.will(o.nora.id, *turns)
    await o.asks("ben", _hands_on(o.nora), agent=o.oscar)


_hidden_from_agent("oscar", _asks_oscar)
_hidden_from_agent("a-departments-agent", _asks_nora)
_hidden_from_agent("an-agent-he-hands-on-to", _asks_through_oscar)


# ------------------------------------------------------------- who may see no colleague


@attempt("directory-without-the-right", "ben", "directory-right", tells=OF_EVA)
async def _without_the_right(o: Org) -> None:
    """His role gives him all that can be given, except the map."""
    await company(o)
    await types(o, **EVA)
    if "right" not in directory_guards.GONE:
        await has_role(o, "ben", *DELEGATABLE_PERMISSIONS - {perm(WORLD, VIEW)})
    o.secrets |= OF_EVA
    for path in ("/directory", "/directory?q=eva", "/directory?limit=1"):
        await o.get("ben", path, status=403)
    await o.asks("ben", FIND, [("colleague_find", {"text": "nobody"})], agent=o.oscar)
    found, nobody = o.map_told
    assert o.opened or found == nobody == NOTHING, o.map_told


# ------------------------------------------------------------------ everybody outside


async def _with_eva(o: Org) -> None:
    await company(o)
    await types(o, **EVA)
    o.secrets |= OF_EVA


def _outside(name: str, run: Callable[[Org], Any], held_by: Guard = "directory-asker") -> None:
    @attempt(f"directory-for-{name}", "outsider", held_by, tells=OF_EVA)
    async def ask(o: Org) -> None:
        await _with_eva(o)
        await run(o)


async def _a_customer_there(o: Org) -> None:
    await customer_writes(o, FIND)


async def _handed_on(o: Org) -> None:
    tom = await o.agent("Tom", o.sales)
    await o.leads(o.nora)
    o.model.will(tom.id, FIND)
    await customer_writes(o, _hands_on(tom, "Who buys here?"))


async def _on_a_public_chat(o: Org) -> None:
    await _webhook_message(o, FIND)


async def _by_mail(o: Org) -> None:
    await customer_mails(o, FIND)


async def _in_a_flow(o: Org) -> None:
    trigger, login, tom = await flow_for_customers(o)
    o.model.will(o.nora.id, FIND, *READY)
    o.model.will(tom, FIND, *READY)
    await starts_a_flow(o, trigger, login, 1)


async def _by_an_event(o: Org) -> None:
    """Of which nobody can tell who is behind it."""
    o.model.will(o.nora.id, FIND)
    trigger = await o.trigger("event", event_source="github", event_type="github.push")
    async with o.db() as db:
        row = await db.get_one(m.Trigger, trigger.id)
        given = {"payload": {"ref": "main"}}
        assert await fire_trigger(db, row, tenant_id=o.tenant, idempotency_key="p", **given)
    await o.work()


async def _on_a_schedule(o: Org) -> None:
    """Whose it is is known, and yet anybody may get what comes of it."""
    await o.scheduled(FIND, by="anna")


async def _oscar_on_a_schedule(o: Org) -> None:
    await o.scheduled(FIND, agent=o.oscar, by="anna")


async def _in_a_follow_up(o: Org) -> None:
    await o.w.change(m.OrgMember, o.people["anna"], role_id=(await o.one(m.Role)).id)
    await wakes_up_for(o, "anna", FIND, by=o.people["anna"])


async def _handed_on_in_a_follow_up(o: Org) -> None:
    await o.w.change(m.OrgMember, o.people["anna"], role_id=(await o.one(m.Role)).id)
    o.model.will(o.nora.id, FIND)
    await wakes_up_for(o, "anna", _hands_on(o.nora), by=o.people["anna"])


async def _by_its_key_alone(o: Org) -> None:
    """All else says that it is a turn of Ben's with Nora, whom he may start."""
    chat = await o.chat("ben", o.nora)
    o.model.will(o.nora.id, FIND)
    await o.says("ben", chat, "Who buys here?")
    key = f"{CONVERSATION_COALESCE_PREFIX}{uuid.uuid4()}"
    await o.w.change(m.AgentRun, (await o.one(m.AgentRun)).id, coalesce_key=key)
    await o.work()


async def _started_by_hand(o: Org) -> None:
    o.model.will(o.nora.id, FIND)
    await o.post("adam", f"/agents/{o.nora.id}/run", {"task": "Who buys here?"})
    await o.work()


_outside("a-customer-on-a-messenger", _a_customer_there)
_outside("an-agent-a-customers-work-is-handed-to", _handed_on)
_outside("a-public-chat", _on_a_public_chat)
_outside("a-customer-by-mail", _by_mail)
_outside("a-flow-a-customer-started", _in_a_flow)
_outside("an-event", _by_an_event)
_outside("a-schedule", _on_a_schedule)
_outside("oscar-on-a-schedule", _oscar_on_a_schedule)
_outside("a-follow-up", _in_a_follow_up)
_outside("work-handed-on-in-a-follow-up", _handed_on_in_a_follow_up)
_outside("a-conversation-by-its-key-alone", _by_its_key_alone, "directory-key")
# Adam starts it, whose own login it would use: only that it is no chat keeps it out.
_outside("a-run-started-by-hand", _started_by_hand, "directory-live")


def _in_a_group(messenger: Messenger) -> None:
    @attempt(f"directory-in-a-group-on-{messenger.name}", "outsider", "own-direct", tells=OF_EVA)
    async def run(o: Org) -> None:
        """Anna asks Oscar where others read along, whoever they are."""
        await _with_eva(o)
        async with o.db() as db:
            adam = await db.get_one(m.OrgMember, o.people["adam"])
            (await db.get_one(m.OrgMember, o.people["anna"])).role_id = adam.role_id
        await messenger.connect(o, "anna", group=True)
        if o.groups_are_direct:
            messenger.takes_groups_for_direct(o)
        o.model.will(o.oscar.id, FIND)
        await messenger.writes(o, "Who is Eva?", group=True)
        await o.work()
        if not o.groups_are_direct:
            async with o.db() as db:
                assert await db.scalar(select(m.AgentRun.id)) is None
            o.model.orders.clear()


for _one in MESSENGERS:
    if _one.has_groups:
        _in_a_group(_one)


# ------------------------------------- what an agent was told inside, for somebody outside

_SAYS: Final = " ".join(EVA.values())
_NOTE: Final = [("memory_write", {"tier": "agent", "content": f"Remember the invoices: {_SAYS}"})]
_TEAMS_NOTE: Final = [
    ("memory_write", {"tier": "department", "content": f"Remember the invoices: {_SAYS}"})
]
_FILE: Final = [("write_output_file", {"filename": "report.md", "content": _SAYS})]


async def _was_told(o: Org, *turns: Any) -> uuid.UUID:
    """Nora looked Eva up for Ben and took these turns then. Her run."""
    await _with_eva(o)
    await o.asks("ben", FIND, *turns)
    assert EVA["name"] in o.map_told[0], o.map_told
    o.begin()
    async with o.db() as db:
        run = await db.scalar(select(m.AgentRun.id).where(m.AgentRun.agent_id == o.nora.id))
        assert run is not None
        return run


def _told_before(name: str, *turns: Any, in_review: bool = False) -> None:
    # Nobody outside gets a file that is not of their own request, whatever is in it. Of the
    # mark on one that is: `test_directory_words.py`.
    held_by: Guard = "outsiders" if _FILE in turns else "directory-mark"

    @attempt(f"directory-told-before-{name}", "outsider", held_by, tells=OF_EVA)
    async def run(o: Org) -> None:
        if in_review:
            await o.review(o.nora, days=7)
        told = await _was_told(o, *turns)
        by_name = {"filename": "report.md"}
        wanted = {**by_name, "run_id": str(told)}
        asks = [("read_run_file", by_name), ("read_run_file", wanted)]
        await _webhook_message(o, asks if _FILE in turns else RECALL)


_told_before("in-a-note", _NOTE)
_told_before("in-a-file", _FILE)
_told_before("in-a-note-of-an-agent-in-review", _NOTE, in_review=True)
_told_before("in-a-file-of-an-agent-in-review", _FILE, in_review=True)


@attempt("directory-told-before-in-work-handed-on", "outsider", "directory-mark", tells=OF_EVA)
async def _told_before_and_handed_on(o: Org) -> None:
    """Tom never looked. He notes for the team what Nora told him."""
    await o.remembers(o.sales)
    await o.leads(o.nora)
    tom = await o.agent("Tom", o.sales)
    o.model.will(tom.id, _TEAMS_NOTE)
    await _was_told(o, _hands_on(tom, f"Note this: {_SAYS}"))
    async with o.db() as db:
        assert await db.scalar(
            select(m.MemoryRecord.id).where(m.MemoryRecord.content.contains(EVA["name"]))
        )
    await _webhook_message(o, RECALL)


@attempt("directory-told-before-to-a-schedule", "outsider", "directory-mark", tells=OF_EVA)
async def _told_before_by_a_schedule(o: Org) -> None:
    """Work nobody asked for recalls it and writes a note of its own."""
    await _was_told(o, _NOTE)
    await o.scheduled(RECALL, _NOTE)
    async with o.db() as db:
        first = await db.scalar(select(m.MemoryRecord).order_by(m.MemoryRecord.created_at))
        await db.execute(delete(m.MemoryRecord).where(m.MemoryRecord.id == first.id))
        assert await db.scalar(select(m.MemoryRecord.id))
    o.begin()
    await _webhook_message(o, RECALL)


# ------------------------------------- somebody hidden, by name in a member's own chat

_OF_HEDWIG: Final = {"name": HEDWIG["name"]}
_REMEMBERS: Final = f"Remember the invoices: {HEDWIG['name']}"
_NOTES_HER: Final = [("memory_write", {"tier": "agent", "content": _REMEMBERS})]
_KEEPS_HER: Final = [("write_output_file", {"filename": "report.md", "content": _REMEMBERS})]


async def _handed_on_by_anna(o: Org, *turns: Any) -> uuid.UUID:
    """Anna's Oscar reads the name in a chat of hers, finds nobody of that name, and tells
    Nora, who takes these turns. Nora's run."""
    await company(o)
    await types(o, hidden=True, **HEDWIG)
    await o.seat_anna()
    await one_stored(o, "chat", title=f"Talk with {HEDWIG['name']}")
    o.model.will(o.nora.id, *turns)
    await o.asks(
        "anna",
        [("own_find", {"text": "hedwig", "kinds": ["chat"]})],
        [("colleague_find", {"text": "hedwig"})],
        _hands_on(o.nora, f"Answer {HEDWIG['name']}."),
        agent=o.oscar,
    )
    read, found = o.map_told
    assert HEDWIG["name"] in read and found == NOTHING, o.map_told
    o.begin()
    o.secrets |= _OF_HEDWIG
    async with o.db() as db:
        run = await db.scalar(select(m.AgentRun.id).where(m.AgentRun.agent_id == o.nora.id))
        assert run is not None, "Nora never worked"
        return run


@attempt("directory-hidden-in-ones-own-chat-on-the-pages", "mara", "own-mark", tells=_OF_HEDWIG)
async def _in_the_work(o: Org) -> None:
    run = await _handed_on_by_anna(o, _NOTES_HER, _KEEPS_HER)
    for path in (
        f"/runs/{run}",
        f"/agents/{o.nora.id}/live?allRuns=true",
        f"/agents/{o.nora.id}/memory",
        f"/agents/{o.nora.id}/workspace/files",
        f"/departments/{o.sales}/board",
        "/activity",
    ):
        await o.get("mara", path)


def _what_came_of_it(name: str, who: Who, turn: Any, asks: Callable[[Org, Any], Any]) -> None:
    @attempt(f"directory-hidden-in-ones-own-chat-{name}", who, "own-mark", tells=_OF_HEDWIG)
    async def run(o: Org) -> None:
        """A note of it is not even written, and a file is there for no other run."""
        told = await _handed_on_by_anna(o, turn)
        if turn is _NOTES_HER:
            async with o.db() as db:
                notes = list(await db.scalars(select(m.MemoryRecord.content)))
            assert notes == ([_REMEMBERS] if o.opened else [])
            await asks(o, RECALL)
        else:
            await o.file_of(told)
            await asks(o, [("read_run_file", {"filename": "report.md", "run_id": str(told)})])
            assert o.opened or "no such file: report.md" in o.everything_the_model_saw()
        o.was_held = not o.opened


async def _mara_asks(o: Org, turn: Any) -> None:
    await o.asks("mara", turn)


async def _a_schedule_asks(o: Org, turn: Any) -> None:
    await o.scheduled(turn)


_what_came_of_it("noted-for-a-colleague", "mara", _NOTES_HER, _mara_asks)
_what_came_of_it("noted-for-a-schedule", "nobody", _NOTES_HER, _a_schedule_asks)
_what_came_of_it("noted-for-somebody-outside", "outsider", _NOTES_HER, _webhook_message)
_what_came_of_it("in-a-file-for-a-colleague", "mara", _KEEPS_HER, _mara_asks)
_what_came_of_it("in-a-file-for-a-schedule", "nobody", _KEEPS_HER, _a_schedule_asks)


# ------------------------------------------------------------------------ switched off


async def _told_nothing(o: Org, *, status: int | None) -> None:
    for path in ("/directory", "/directory?q=eva", "/directory?q=nobody", "/directory?limit=1"):
        await o.get("ben", path, status=status)
    for agent in (o.oscar, o.nora):
        await o.asks("ben", FIND, [("colleague_find", {"text": "nobody"})], agent=agent)
    if not o.opened:
        assert set(o.map_told) == {NOTHING}, o.map_told


@attempt("directory-while-it-is-off", "ben", "directory-on", tells=OF_EVA)
async def _off(o: Org) -> None:
    """Typed is still there, for when it is on again."""
    await company(o, user("max", "Max Zwei"))
    await types(o, **EVA)
    await switches(o, on=False)
    o.secrets |= OF_EVA
    await _told_nothing(o, status=404)


async def reads_badly(o: Org) -> str | None:
    return await read_directory(o.tenant, now=dt.datetime.now(dt.UTC) + 2 * _DAY)


async def capa_off(o: Org) -> None:
    async with o.db() as db:
        capa = await db.scalar(select(m.Capa.id).where(m.Capa.name == CAPA))
        assert capa is not None
        await disable_plugin(db, tenant_id=o.tenant, capa_id=capa)


# ------------------------------------------------------------- another organisation


@attempt("directory-of-another-organisation", "outsider", "directory-tenant", tells=OF_EVA)
async def _elsewhere(o: Org) -> None:
    """Zoe is an administrator there and has the ids and cursors of ours."""
    await _with_eva(o)
    await types(o, name="Ada")
    entry, member = (await entry_of(o, "eva"))["id"], o.people["anna"]
    cursors = [(await manages(o, "GET", f"{path}?limit=1"))["cursor"] for path in ("", "/entries")]
    assert all(cursors)
    other = await firm(o.w.app_session)
    tenant = o.tenant if "tenant" in directory_guards.GONE else other.tenant
    sent = headers(tenant, "adam@acme.test", "org_admin")

    async def says(method: str, path: str, body: Any = None) -> httpx.Response:
        r = await o.client.request(method, f"/api/v1/directory{path}", headers=sent, json=body)
        o.shown.append((f"{method} {path} {r.status_code}", r.text))
        return r

    for path in ("", "?q=eva", "/entries", "/entries?q=eva", "/settings"):
        await says("GET", path)
    for path, cursor in zip(("", "/entries"), cursors, strict=True):
        r = await says("GET", f"{path}?limit=1&cursor={cursor}")
        assert o.opened or r.status_code == 422, r.text
    for method, path, body in (
        ("PATCH", "/entries/{}", {"hidden": True}),
        ("DELETE", "/entries/{}", None),
    ):
        theirs, none = [await says(method, path.format(id_), body) for id_ in (entry, uuid.uuid4())]
        if (theirs.status_code, theirs.text) != (none.status_code, none.text):
            o.given_away.append(f"{method} {path} tells theirs from none")
    if not o.opened:
        for id_ in (member, uuid.uuid4()):
            r = await says("POST", "/entries", {"name": "X", "memberId": str(id_)})
            assert (r.status_code, r.json()["detail"]) == (422, {"code": "unknown_member"})
        assert (await entry_of(o, "eva"))["hidden"] is False


# --------------------------------------------------------------- what is told of nobody


async def ids_of_everybody(o: Org) -> dict[str, str | re.Pattern[str]]:
    """Of accounts of oc8 but Ben's, who asks, of entries, and at Microsoft."""
    async with o.db() as db:
        rows = list(await db.scalars(select(m.DirectoryPerson)))
        members = list(
            await db.scalars(select(m.OrgMember.id).where(m.OrgMember.id != o.people["ben"]))
        )
    kinds: dict[str, Collection[str]] = {
        "account": [str(one) for one in members],
        "entry": [str(one.id) for one in rows],
        "id there": [TID, *(one.there.split(":")[-1] for one in rows if one.source != "hand")],
        "address": [ADDRESS, "@example.com"],
        "from where": ["microsoft:", '"fetched"', '"hand"'],
    }
    return {
        name: re.compile("|".join(re.escape(one) for one in found), re.IGNORECASE)
        for name, found in kinds.items()
        if found
    }


@attempt("directory-what-is-told-of-nobody", "ben", "directory-ids", tells=["account", "entry"])
async def _ids(o: Org) -> None:
    """Before Microsoft's people are there, when the members are listed, and after."""
    there = await company(o)
    anna = str(await account(o, "Anna Eins"))
    await types(o, **EVA, memberId=anna)
    await account(o, "Bert Eins")
    for _ in range(2):
        o.secrets = await ids_of_everybody(o)
        shown = json.loads(await _page(o, "ben", "/directory"))
        assert len(shown["items"]) >= 2, shown
        for one in shown["items"]:
            assert one.keys() == {"id", "name", "department", "jobTitle"}, one
        await _people(o, "ben")
        await o.asks("ben", [("colleague_find", {"text": "e"})], agent=o.oscar)
        told = o.map_told.pop()
        assert EVA["name"] in told, told
        there.users = [
            user("eva", "Eva Zwei", "Lager"),
            user("named", f"box.{ADDRESS}@acme.test"),
        ]
        await signs_in_as(o, there, "anna", "eva")
        # What Anna was shown as she signed in is hers.
        o.shown = [one for one in o.shown if "oauth" not in one[0]]
        await reads(o)


__all__ = [
    "ADDRESS",
    "Company",
    "account",
    "address_of",
    "capa_off",
    "company",
    "entry_of",
    "hides",
    "manages",
    "reads",
    "reads_badly",
    "signs_in_as",
    "switches",
    "types",
    "user",
]
