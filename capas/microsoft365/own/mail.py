"""The mails of a member's inbox and sent folder: who, when and what about.

The first round of a delta query with a filter brings the newest 5,000 mails and leaves out
the rest without a word. So what is older than those is listed after it, and then come the
changes. A mail that is moved gets another id: the old one is gone from
its folder, and the new one is in the other folder or in none of the two."""

from __future__ import annotations

import datetime as dt
import logging
from collections.abc import AsyncIterator, Iterable, Mapping
from typing import Any, Final
from urllib.parse import quote

from oc8.oauth.http import get_client
from oc8.world.own.contract import OwnChange, OwnGone, OwnLogin, OwnToken, Window
from own.graph import (
    GRAPH,
    Graph,
    GraphFailed,
    NotThere,
    Page,
    Unreadable,
    iso,
    moment,
    participant,
    participants,
    text,
    web,
)

logger = logging.getLogger(__name__)

FOLDERS: Final = ("inbox", "sentitems")
PAGE_SIZE: Final = 200
_ABOUT: Final = (
    "subject",
    "from",
    "toRecipients",
    "ccRecipients",
    "receivedDateTime",
    "sentDateTime",
    "conversationId",
    "webLink",
    "isDraft",
)
_SELECT: Final = {"$select": ",".join(("id", *_ABOUT))}
_KEEP: Final = ("id", "@removed", *_ABOUT)
_NEWEST_FIRST: Final = {"$orderby": "receivedDateTime desc"}
_SECOND: Final = dt.timedelta(seconds=1)


class Mail:
    async def changes(
        self, login: OwnLogin, token: dict[str, Any] | None, window: Window
    ) -> AsyncIterator[OwnChange | OwnGone | OwnToken]:
        #: By folder one of `first`, the link the first round goes on from; `changes`,
        #: the one the changes come from, with `list` while the rest is listed; or
        #: `changes` alone. `to`: the time it has got to, going back.
        at: dict[str, dict[str, Any]] = {**(token or {})}
        async with get_client() as client:
            graph = Graph(client, login.fields.get("access_token", ""))
            for folder in FOLDERS:
                while "changes" not in at.get(folder, {}):
                    page = await _first(graph, folder, at.get(folder, {}), window)
                    for item in await _entries(graph, page.items, folder):
                        yield item
                    to = _back_to(page.items, at.get(folder, {}).get("to"))
                    so_far = {"to": to} if to else {}
                    if page.up_to_date:
                        at[folder] = {"changes": page.link, "list": so_far}
                    else:
                        at[folder] = {"first": _on(page), **so_far}
                    yield OwnToken({**at})
                while (listed := at[folder].get("list")) is not None:
                    page = await _listed(graph, folder, listed, window)
                    for item in await _entries(graph, page.items, folder):
                        yield item
                    at[folder] = {"changes": at[folder]["changes"]}
                    if page.link is not None:
                        at[folder]["list"] = _further(page.link, page.items, listed)
                    yield OwnToken({**at})
                while True:
                    page = await graph.follow(at[folder]["changes"], _KEEP, size=PAGE_SIZE)
                    for item in await _entries(graph, page.items, folder):
                        yield item
                    at[folder] = {"changes": _on(page)}
                    yield OwnToken({**at})
                    if page.up_to_date:
                        break


def _on(page: Page) -> str:
    if page.link is None:
        raise GraphFailed("no link to go on from")
    return page.link


def _folder(folder: str) -> str:
    return f"{GRAPH}/me/mailFolders/{folder}/messages"


async def _first(graph: Graph, folder: str, at: Mapping[str, Any], window: Window) -> Page:
    if "first" in at:
        return await graph.follow(at["first"], _KEEP, size=PAGE_SIZE)
    which = {"$filter": f"receivedDateTime ge {iso(window.since)}", **_NEWEST_FIRST}
    params = {**_SELECT, **which}
    return await graph.page(f"{_folder(folder)}/delta", _KEEP, params, size=PAGE_SIZE)


async def _listed(graph: Graph, folder: str, at: Mapping[str, Any], window: Window) -> Page:
    if "link" in at:
        return await graph.follow(at["link"], _KEEP, size=PAGE_SIZE)
    which = f"receivedDateTime ge {iso(window.since)}"
    if "to" in at:
        which += f" and receivedDateTime le {at['to']}"
    params = {**_SELECT, "$filter": which, **_NEWEST_FIRST, "$top": str(PAGE_SIZE)}
    return await graph.page(_folder(folder), _KEEP, params, size=PAGE_SIZE)


def _further(
    link: str, items: Iterable[Mapping[str, Any]], at: Mapping[str, Any]
) -> dict[str, Any]:
    """Where listing goes on. By the time of the oldest: a link counts mails, so of those
    deleted meanwhile as many others would be passed over. Only within one second, where
    more came than fit on a page, the link has to do."""
    before = at.get("to")
    to = _back_to(items, before)
    if to is not None and to != before:
        return {"to": to}
    return {"link": link, **({"to": before} if before else {})}


def _back_to(items: Iterable[Mapping[str, Any]], before: str | None) -> str | None:
    """The time of the oldest so far, up to the end of its second: fractions are not
    said."""
    times = [when for item in items if (when := _when(item, "receivedDateTime")) is not None]
    try:
        oldest = [iso(min(times) + _SECOND)] if times else []
    except OverflowError:
        # From the last second there is.
        oldest = []
    return min([*([before] if before else []), *oldest], default=None)


async def _entries(
    graph: Graph, items: Iterable[dict[str, Any]], folder: str
) -> list[OwnChange | OwnGone]:
    entries: list[OwnChange | OwnGone] = []
    odd = 0
    for item in items:
        there = text(item.get("id"))
        if not there:
            odd += 1
        elif "@removed" in item:
            entries.append(OwnGone(there))
        elif any(name in item for name in _ABOUT):
            # Else something changed that is not kept, like that it was read.
            try:
                entry = await _entry(graph, there, item, folder)
            except (Unreadable, TypeError, ValueError, OverflowError):
                odd += 1
                continue
            if entry is not None:
                entries.append(entry)
    if odd:
        logger.warning("own: %d mails that cannot be read were left out", odd)
    return entries


async def _entry(
    graph: Graph, there: str, item: dict[str, Any], folder: str
) -> OwnChange | OwnGone | None:
    if _when(item, "receivedDateTime") is None or any(
        name not in item for name in ("subject", "isDraft", "toRecipients")
    ):
        # Only what changed was sent.
        try:
            url = f"{GRAPH}/me/messages/{quote(there, safe='')}"
            item = {**item, **await graph.one(url, _KEEP, _SELECT)}
        except NotThere:
            return OwnGone(there)
    if item.get("isDraft") is True:
        return None
    sent = folder == "sentitems"
    when = (_when(item, "sentDateTime") if sent else None) or _when(item, "receivedDateTime")
    if when is None:
        raise ValueError("no time")
    sender = participant(item.get("from"), "from")
    return OwnChange(
        there=there,
        kind="mail",
        title=text(item.get("subject")),
        starts_at=when,
        outgoing=sent,
        thread=text(item.get("conversationId")) or None,
        url=web(item.get("webLink")),
        people=(
            *([sender] if sender is not None else []),
            *participants(item.get("toRecipients"), "to"),
            *participants(item.get("ccRecipients"), "to"),
        ),
    )


def _when(item: Mapping[str, Any], name: str) -> dt.datetime | None:
    try:
        return moment(item.get(name))
    except ValueError:
        return None
