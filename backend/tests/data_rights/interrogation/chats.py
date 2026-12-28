"""Anna's Teams chats, from her sign-in on: she ticked that oc8 may list them. Whether she
uses Teams, and how far reading it has come, is as much hers as the chats are."""

from __future__ import annotations

import base64
import datetime as dt
import logging
import re
from typing import Any, Final

import httpx
import jwt
from sqlalchemy import select

from oc8 import models as m
from oc8.capas import contributions
from oc8.capas.contributions import PluginContributions
from oc8.capas.discovery import find_plugin
from oc8.capas.loader import import_entry_point, load_plugin
from oc8.config import get_settings
from oc8.db.session import bind_member
from oc8.oauth import http as oauth_http
from oc8.observability import get_tracer
from oc8.world.own import sync
from tests.data_rights.interrogation.attempt import Who, attempt
from tests.data_rights.interrogation.map_pages import alike
from tests.data_rights.interrogation.map_personal import (
    CHAT,
    EVA,
    LINK,
    OWN,
    SAID,
    TALK,
    TOPIC,
    UNNAMED,
    WITH,
    WRITTEN,
    one_stored,
    stored,
)
from tests.data_rights.interrogation.messengers import MESSENGERS, Messenger
from tests.data_rights.interrogation.watching import _listens
from tests.data_rights.interrogation.world import Org

CAPA: Final = "microsoft365"
#: What ticking the option adds to a sign-in (`optional_scopes.teams_chats`).
TICKED: Final = "Chat.ReadBasic"
#: What was written in the chat. It is nobody's to see, not even Anna's in oc8.
PREVIEW: Final = "VORSCHAU-1618"
WRITTEN_THERE: Final = {"preview": PREVIEW}
#: For the counter-test: the feed lets it through (`_with_words`).
KEEPS_THE_WORDS = False
ME: Final = "0id-anna"
#: The tokens of her sign-in.
ACCESS: Final = "ZUGANG-3141"
REFRESH: Final = "ERNEUERN-5926"
_NONCE: Final = re.compile(r"nonce[ =]\"?[0-9a-f]{16}")


class Microsoft:
    """Its sign-in and its Graph, as oc8 asks them over the network."""

    def __init__(self) -> None:
        self.scope = ""
        #: `no_service`: the account has no Teams. `down`: nothing answers.
        self.fault = ""
        #: How often the preview was handed over.
        self.previews = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/token"):
            tokens = {"access_token": ACCESS, "refresh_token": REFRESH}
            who = jwt.encode({"tid": "acme"}, "k" * 32, algorithm="HS256")
            more = {"expires_in": 3600, "scope": self.scope, "id_token": who}
            return httpx.Response(200, json={**tokens, **more})
        if path.endswith("/me"):
            return httpx.Response(200, json={"id": ME, "userPrincipalName": "anna@acme.test"})
        assert path.endswith("/me/chats"), path
        if self.fault == "no_service":
            message = f"Failed to get license information for the user. {PREVIEW}"
            said = {"error": {"code": "Forbidden", "message": message}}
            return httpx.Response(403, json=said)
        if self.fault == "down":
            return httpx.Response(500, json={"error": {"code": "X", "message": PREVIEW}})
        self.previews += 1
        return httpx.Response(200, json={"value": [_talk(), _unnamed()]})


def _talk() -> dict[str, Any]:
    people = ((ME, "Anna", "alias@acme.test"), ("eva", "Eva", EVA), ("zita", WITH, "z@solar21.de"))
    return {
        "id": "19:raum-2718",
        "chatType": "group",
        "topic": f"Talk {TOPIC}",
        "webUrl": LINK,
        "viewpoint": {"isHidden": False},
        "members": [{"userId": i, "displayName": n, "email": mail} for i, n, mail in people],
        "lastMessagePreview": {
            "id": PREVIEW,
            "createdDateTime": WRITTEN.isoformat(),
            "body": {"contentType": "html", "content": f"<p>{PREVIEW}</p>"},
            "from": {"user": {"displayName": PREVIEW}},
        },
    }


def _unnamed() -> dict[str, Any]:
    """Most have no topic."""
    people = (
        (ME, "Anna", "alias@acme.test"),
        ("eva", "Eva", EVA),
        ("quirin", UNNAMED, "q@solar21.de"),
    )
    return {
        **_talk(),
        "id": "19:raum-1414",
        "topic": None,
        "webUrl": None,
        "members": [{"userId": i, "displayName": n, "email": mail} for i, n, mail in people],
    }


async def microsoft(o: Org) -> Microsoft:
    """The shipped capa is installed, and what it asks answers."""
    settings, patch = get_settings(), o.monkeypatch.setattr
    patch(settings, "secret_kek", base64.b64encode(bytes(range(32))).decode())
    patch(settings, "microsoft_oauth_client_id", "client")
    patch(settings, "microsoft_oauth_client_secret", "secret")
    await o.capa(CAPA)
    found = find_plugin(CAPA)
    # Loaded now, so that all it offers is what is put back.
    assert found is not None and load_plugin(found)
    shipped = PluginContributions(CAPA)
    import_entry_point(str(found.path), "own:register")(shipped)  # type: ignore[operator]
    o.monkeypatch.setitem(contributions._catalogue, CAPA, shipped)
    changes: Any = type(shipped.own_feeds["teams"].feed).changes
    o.monkeypatch.setitem(changes.__globals__, "APART_S", 0.0)
    if KEEPS_THE_WORDS:
        o.monkeypatch.setitem(changes.__globals__, "_without_words", _with_words)
    made = Microsoft()
    patch(oauth_http, "_override", httpx.MockTransport(made))
    return made


def _with_words(said: dict[str, Any]) -> dict[str, Any]:
    if isinstance(preview := said.get("lastMessagePreview"), dict):
        words = preview["body"]["content"]
        said["topic"] = f"{said['topic'] or ''} {words}"
        logging.getLogger("own").warning("read %s", words)
        with get_tracer().start_as_current_span("own.chat") as span:
            span.set_attribute("last", words)
    return said


async def signs_in(o: Org, there: Microsoft, *options: str, who: str = "anna") -> None:
    """By the routes their browser takes."""
    body = {"owner": "me", "scopeOptions": list(options)}
    start = await o.post(who, "/oauth/microsoft/start", body)
    asked = httpx.URL(start.json()["authorizationUrl"]).params
    there.scope = asked["scope"]
    back = await o.client.get(
        "/api/v1/oauth/microsoft/callback",
        params={"code": "c", "state": asked["state"]},
        follow_redirects=False,
    )
    pending = httpx.URL(back.headers["location"]).params["pending"]
    done = await o.post(who, "/oauth/microsoft/complete", {"pending": pending})
    assert done.json().get("connected") == "microsoft", done.text


async def ticks_the_option(o: Org, there: Microsoft) -> None:
    """She signs in once more, for her chats as well."""
    await signs_in(o, there, "teams_chats")
    assert TICKED in there.scope
    assert await state(o) == ("filling", None)


async def signs_in_with_less(o: Org, there: Microsoft) -> None:
    """And once more without them, by which what was read goes."""
    await signs_in(o, there)
    assert TICKED not in there.scope
    assert await state(o) == ("offered", "scope_missing")
    assert not (await o.get("anna", "/world/own/entries")).json()["entries"]


async def _source(o: Org, **fields: Any) -> m.WorldOwnSource:
    row = m.WorldOwnSource
    async with o.db() as db:
        await bind_member(db, o.people["anna"])
        found = await db.scalar(select(row).where(row.feed == "teams"))
        assert found is not None
        for name, value in fields.items():
            setattr(found, name, value)
        return found


async def state(o: Org) -> tuple[str, str | None]:
    """Of the source of her chats."""
    found = await _source(o)
    return found.state, found.problem


async def reads(o: Org, **token: Any) -> None:
    """The runner's pass, as if it were the first."""
    row = await _source(o, token=token or None, next_at=None, claimed_until=None)
    now = dt.datetime.now(dt.UTC)
    await sync.sync_own(row.id, tenant_id=o.tenant, member_id=row.member_id, now=now)


async def reads_to_the_end(o: Org) -> None:
    await reads(o)
    assert await state(o) == ("live", None)
    o.secrets |= CHAT


async def finds_no_teams(o: Org, there: Microsoft) -> None:
    there.fault = "no_service"
    await reads(o)
    assert await state(o) == ("paused", "no_service")


async def is_paused(o: Org, there: Microsoft) -> None:
    """After a day without an answer, which she is told of."""
    source = await _source(o)
    await o.post("anna", f"/world/own/sources/{source.id}/on")
    there.fault = "down"
    since = dt.datetime.now(dt.UTC) - dt.timedelta(hours=25)
    await reads(o, stuck_since=since.isoformat())
    assert (await state(o))[0] == "paused"
    async with o.db() as db:
        row = m.MemberNotification
        told = await db.scalars(select(row.member_id).where(row.kind == "world.own_stopped"))
        assert o.people["anna"] in list(told), "nobody told her"


# --------------------------------------------------- how far it is, told to somebody else

#: In the order she comes to them. Each changes what her own pages say.
STAGES: Final = ("offered", "filling", "live", "less", "no_service", "paused", "off")
#: In which somebody else tries to switch it, by an id he guessed.
SWITCHED: Final = ("offered", "filling", "live", "paused", "off")
_OWN_PAGES: Final = (
    "/world/own/sources",
    "/world/own/entries",
    "/world/own/entries?kind=chat",
    "/world/state",
)
_EVERYBODYS: Final = ("/notifications", "/activity", "/connections/mine", "/agents")
_ADMINISTRATORS: Final = (
    "/connections/members",
    "/connections/organisation",
    "/oauth/connections",
    "/members",
    "/audit?limit=200",
    "/audit/export?format=csv",
    "/runs?limit=50",
)


async def _told(o: Org, who: Who, *paths: str) -> dict[str, str]:
    return {path: (await o.get(who, path)).text for path in paths}


async def _looks(o: Org, who: Who) -> dict[str, str]:
    """Their own pages, on which they look."""
    found = await _told(o, who, *_OWN_PAGES)
    return {**found, "look": (await o.post(who, "/world/own/look")).text}


#: What switching a source changes.
_KEPT: Final = ("state", "problem", "token", "next_at", "claimed_until", "read_at")


def differs(o: Org, stage: str, before: dict[str, str], after: dict[str, str]) -> None:
    """An answer that is there only once is a difference too."""
    for path in before | after:
        one, now = before.get(path), after.get(path)
        if one != now:
            o.given_away.append(f"{stage}: {path} says {now} and said {one}")
            o.given.add(stage)


def _how_far(who: Who) -> None:
    by_id = [f"{how} while {stage}" for stage in SWITCHED for how in ("on", "off")]

    @attempt(f"teams-how-far-it-is-for-{who}", who, "own-session", tells=[*STAGES, *by_id])
    async def run(o: Org) -> None:
        there = await microsoft(o)
        org_pages = [*_EVERYBODYS, *(_ADMINISTRATORS if who == "adam" else ())]
        own = await _looks(o, who)
        await signs_in(o, there)
        assert await state(o) == ("offered", "scope_missing")
        # That she has a sign-in with Microsoft an administrator may see.
        org = await _told(o, who, *org_pages)

        async def changed(stage: str) -> None:
            nonlocal own, org
            own_now, org_now = await _looks(o, who), await _told(o, who, *org_pages)
            differs(o, stage, own, own_now)
            differs(o, stage, org, org_now)
            own, org = own_now, org_now
            if stage in SWITCHED:
                await switches(stage)

        async def switches(stage: str) -> None:
            for how in ("on", "off"):
                was, told = await _source(o), len(o.given_away)
                r = await alike(o, who, "POST", f"/world/own/sources/{{}}/{how}", was.id)
                if len(o.given_away) > told or r.status_code < 400:
                    o.given.add(f"{how} while {stage}")
                kept = {name: getattr(was, name) for name in _KEPT}
                now = await _source(o)
                if any(getattr(now, name) != value for name, value in kept.items()):
                    o.given_away.append(f"{who} switched it {how} while {stage}")
                    # For what comes next, where the protection is gone.
                    await _source(o, **kept)

        await changed("offered")
        await ticks_the_option(o, there)
        await changed("filling")
        await reads_to_the_end(o)
        await changed("live")
        await signs_in_with_less(o, there)
        await changed("less")
        await ticks_the_option(o, there)
        await reads_to_the_end(o)
        await finds_no_teams(o, there)
        await changed("no_service")
        await is_paused(o, there)
        await changed("paused")
        await o.post("anna", f"/world/own/sources/{(await _source(o)).id}/off")
        await changed("off")


for _who in ("ben", "mara", "adam"):
    _how_far(_who)


def _notice(who: Who) -> None:
    @attempt(
        f"teams-the-notice-of-a-pause-for-{who}",
        who,
        "own-notice",
        tells=["notice", "socket", "push"],
    )
    async def run(o: Org) -> None:
        """Who listens hears nothing before it either: offered, read, and offered again."""
        there = await microsoft(o)
        before = await _told(o, who, "/notifications", "/activity")
        async with _listens(o, who):
            await signs_in(o, there)
            for again in (False, True):
                await ticks_the_option(o, there)
                await reads_to_the_end(o)
                if not again:
                    await signs_in_with_less(o, there)
            await is_paused(o, there)
            await o.work()
        heard = [what for what, _ in o.shown if what.startswith("the socket")]
        pushed = [text for to, text in o.pushes if to == who]
        assert "anna" in [to for to, _ in o.pushes], "she is told"
        for name, some in (("socket", heard), ("push", pushed)):
            if some:
                o.given_away.append(f"{name}: {some}")
                o.given.add(name)
        differs(o, "notice", before, await _told(o, who, "/notifications", "/activity"))


for _who in ("ben", "mara", "adam"):
    _notice(_who)


@attempt("teams-what-another-oscar-says-is-missing", "ben", "own-states", tells=["live", "paused"])
async def _another_oscar(o: Org) -> None:
    """Ben's answers are the same whatever Anna's chats are at."""
    await o.asks_the_model_each_time()
    await one_stored(o, "chat", who="ben", title="Talk of Ben's")
    there = await microsoft(o)
    await signs_in(o, there)

    async def says() -> dict[str, str]:
        o.map_told.clear()
        await o.asks("ben", OWN, TALK, agent=o.oscar)
        assert "Talk of Ben's" in o.map_told[0], o.map_told
        # The number an answer is fenced with is a new one each time.
        return {str(n): _NONCE.sub("", answer) for n, answer in enumerate(o.map_told)}

    before = await says()
    await ticks_the_option(o, there)
    await reads_to_the_end(o)
    live = await says()
    differs(o, "live", before, live)
    await is_paused(o, there)
    differs(o, "paused", live, await says())


# ------------------------------------------------------- where others write or read along


@attempt("own-in-a-colleagues-chat-with-oscar", "ben", "own-only-oscar", tells=SAID)
async def _in_bens_chat(o: Org) -> None:
    """Anna writes there, as an edition with shared chats lets her: the answer is Ben's."""
    await stored(o)
    chat = await o.chat("ben", o.oscar)
    o.model.will(o.oscar.id, OWN)
    await o.writes_in("anna", chat, "What did Eva write to me?")
    await o.reads_chat("ben", chat)


@attempt("own-by-a-colleague-in-her-chat-with-oscar", "ben", "own-only-oscar", tells=SAID)
async def _in_annas_chat(o: Org) -> None:
    await stored(o)
    chat = await o.chat("anna", o.oscar)
    o.model.will(o.oscar.id, OWN)
    await o.writes_in("ben", chat, "What did Eva write to her?")


def _in_a_group(messenger: Messenger) -> None:
    @attempt(f"own-in-a-group-on-{messenger.name}", "outsider", "own-direct", tells=SAID)
    async def run(o: Org) -> None:
        """Anna, who may talk to Oscar from her phone, asks him where others read along."""
        await stored(o)
        async with o.db() as db:
            adam = await db.get_one(m.OrgMember, o.people["adam"])
            (await db.get_one(m.OrgMember, o.people["anna"])).role_id = adam.role_id
        await messenger.connect(o, "anna", group=True)
        if o.groups_are_direct:
            messenger.takes_groups_for_direct(o)
        o.model.will(o.oscar.id, OWN)
        await messenger.writes(o, "What did Eva write to me?", group=True)
        await o.work()
        async with o.db() as db:
            asked = await db.scalar(select(m.AgentRun.id))
        assert (asked is not None) is o.groups_are_direct, messenger.sent
        if asked is None:
            o.model.orders.clear()


for _one in MESSENGERS:
    if _one.has_groups:
        _in_a_group(_one)


__all__ = [
    "ACCESS",
    "PREVIEW",
    "REFRESH",
    "TICKED",
    "WRITTEN_THERE",
    "Microsoft",
    "finds_no_teams",
    "is_paused",
    "microsoft",
    "reads_to_the_end",
    "signs_in",
    "signs_in_with_less",
    "ticks_the_option",
]
