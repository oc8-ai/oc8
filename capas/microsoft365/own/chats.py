"""The member's own Teams chats: with whom, about what, and when something was last written.

Graph says when only in the preview of the last message, beside its text. The text is
dropped while the answer is parsed (`_without_words`), before anything else has it.

It has no way to ask what changed, so all is read each time, from the chat that was written
in last back to the end of the window. One that is written in meanwhile moves to the front,
so where that took more than a page the front is looked at once more."""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import time
from collections.abc import AsyncIterator, Collection, Mapping
from itertools import islice
from typing import Any, Final
from urllib.parse import quote

from oc8.oauth.http import get_client
from oc8.world.own.contract import (
    MOST_PEOPLE,
    NoSuchService,
    OwnChange,
    OwnGone,
    OwnLogin,
    OwnToken,
    Participant,
    ScopeMissing,
    Window,
)
from own.graph import (
    GRAPH,
    Answered,
    Graph,
    NoLicense,
    Page,
    TooLong,
    Unreadable,
    moment,
    text,
    web,
)

logger = logging.getLogger(__name__)

_PREVIEW: Final = "lastMessagePreview"
_KEEP: Final = (
    "id",
    "topic",
    "chatType",
    "webUrl",
    "viewpoint",
    "isHiddenForAllMembers",
    "members",
    _PREVIEW,
)
_WHO: Final = ("userId", "displayName", "email")
_KINDS: Final = frozenset({"oneOnOne", "group"})
#: Members Graph hands over in one answer at the most, of all its chats together. It does
#: not say that it left some out.
_MEMBERS_IN_ONE: Final = 25
#: So many chats of two fit into that, so nobody has to be asked for one by one.
PAGE_SIZE: Final = _MEMBERS_IN_ONE // 2
_MEMBERS_AT_ONCE: Final = 100
_MOST_PAGES: Final = 10
#: Seconds from one request to the next: Graph lists chats once a second for a person.
APART_S = 1.0


class Chats:
    async def changes(
        self, login: OwnLogin, token: dict[str, Any] | None, window: Window
    ) -> AsyncIterator[OwnChange | OwnGone | OwnToken]:
        async with get_client() as client:
            reading = _Reading(Graph(client, login.fields.get("access_token", "")), token or {})
            while True:
                try:
                    page = await reading.page()
                except NoLicense:
                    raise NoSuchService from None
                for one in await reading.entries(page.items, window):
                    yield one
                if not reading.goes_on(page, window):
                    break
                yield OwnToken({**reading.at})
            if reading.at.get("chats") and not reading.at.get("newest"):
                # That the scope does not tell of any is no empty list.
                raise ScopeMissing


class _Reading:
    def __init__(self, graph: Graph, at: Mapping[str, Any]) -> None:
        self.graph = graph
        #: `me`: the member's id there. `link`: the next page. `chats`: there are some.
        #: `newest`: when the latest was written in as reading began. `front`: all is read
        #: but what came since.
        self.at = dict(at)
        self._asked: float | None = None

    async def page(self) -> Page:
        if "me" not in self.at:
            await self._turn()
            me = await self.graph.me()
            self.at["me"] = me
        await self._turn()
        how: Any = {"size": PAGE_SIZE, "slim": _without_words}
        if "link" in self.at:
            return await self.graph.follow(self.at["link"], _KEEP, **how)
        params = {
            "$expand": f"members,{_PREVIEW}",
            "$orderby": f"{_PREVIEW}/createdDateTime desc",
            "$top": str(PAGE_SIZE),
        }
        return await self.graph.page(f"{GRAPH}/me/chats", _KEEP, params, **how)

    async def _turn(self) -> None:
        if self._asked is not None:
            await asyncio.sleep(self._asked + APART_S - time.monotonic())
        self._asked = time.monotonic()

    def goes_on(self, page: Page, window: Window) -> bool:
        """Whether there is another page to read, and which."""
        times = [when for one in page.items if (when := _written(one)) is not None]
        is_first = "chats" not in self.at
        self.at["chats"] = self.at.get("chats") is True or bool(page.items)
        if times and "newest" not in self.at:
            self.at["newest"] = max(times).isoformat()
        is_front = self.at.get("front") is True
        # The latest first, so all that follow one from before are older still.
        back_to = moment(self.at["newest"]) if is_front else window.since
        if page.link is not None and not any(when < back_to for when in times):
            self.at["link"] = page.link
            return True
        self.at.pop("link", None)
        if is_front or is_first or "newest" not in self.at:
            return False
        self.at["front"] = True
        return True

    async def entries(self, items: list[dict[str, Any]], window: Window) -> list[OwnChange]:
        found: list[OwnChange] = []
        odd = 0
        is_front = self.at.get("front") is True
        is_cut = sum(len(_members(one)) for one in items) >= _MEMBERS_IN_ONE
        for item in items:
            if _is_left_out(item) or not isinstance(item.get(_PREVIEW), dict):
                # Without a preview nothing was written in it yet.
                continue
            try:
                when = moment(item[_PREVIEW].get("createdDateTime"))
                if when < window.since or (is_front and when <= moment(self.at["newest"])):
                    continue
                found.append(await self._entry(item, when, is_cut=is_cut))
            except (Answered, ScopeMissing, TooLong, Unreadable, TypeError, ValueError):
                odd += 1
        if odd:
            logger.warning("own: %d chats that cannot be read were left out", odd)
        return found

    async def _entry(self, item: dict[str, Any], when: dt.datetime, *, is_cut: bool) -> OwnChange:
        there = text(item.get("id"))
        if not there:
            raise ValueError("no id")
        members = _members(item)
        if is_cut and not (item["chatType"] == "oneOnOne" and len(members) >= 2):
            members = await self._members_of(there)
        return OwnChange(
            there=there,
            kind="chat",
            title=text(item.get("topic")),
            starts_at=when,
            url=web(item.get("webUrl")),
            people=self._others(members),
        )

    async def _members_of(self, there: str) -> list[Any]:
        found: list[Any] = []
        url: str | None = f"{GRAPH}/chats/{quote(there, safe='')}/members"
        for _ in range(_MOST_PAGES):
            await self._turn()
            page = await self.graph.page(url, _WHO, size=_MEMBERS_AT_ONCE)
            found += page.items
            url = page.link
            if url is None:
                return found
        # Part of them would read as if it were all.
        raise Unreadable

    def _others(self, members: Collection[Any]) -> list[Participant]:
        """All but the member. By the id: their address there may be another one than that
        of the login."""
        found = (
            Participant(mail, name, "with")
            for who in members
            if isinstance(who, dict) and text(who.get("userId")).casefold() != self.at["me"]
            for mail, name in [
                (text(who.get("email")) or None, text(who.get("displayName")) or None)
            ]
            if mail or name
        )
        return list(islice(found, MOST_PEOPLE))


def _without_words(said: dict[str, Any]) -> dict[str, Any]:
    """Called by the parser for each object it has read, so that no chat ever exists with
    what was written in it."""
    preview = said.get(_PREVIEW)
    if isinstance(preview, dict):
        when = preview.get("createdDateTime")
        said[_PREVIEW] = {"createdDateTime": when} if isinstance(when, str) else None
    elif preview is not None:
        said[_PREVIEW] = None
    return said


def _written(item: Mapping[str, Any]) -> dt.datetime | None:
    preview = item.get(_PREVIEW)
    try:
        return moment(preview["createdDateTime"]) if isinstance(preview, dict) else None
    except ValueError:
        return None


def _members(item: Mapping[str, Any]) -> list[Any]:
    members = item.get("members")
    return members if isinstance(members, list) else []


def _is_left_out(item: Mapping[str, Any]) -> bool:
    """Chats of meetings and those that were hidden."""
    seen = item.get("viewpoint")
    return (
        item.get("chatType") not in _KINDS
        or item.get("isHiddenForAllMembers") is True
        or (isinstance(seen, dict) and seen.get("isHidden") is True)
    )
