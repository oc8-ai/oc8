"""A mailbox that is not there: a list of entries and a log of what changed in it."""

from __future__ import annotations

import asyncio
import datetime as dt
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field, replace
from typing import Any

from oc8.world.own.contract import (
    OwnChange,
    OwnGone,
    OwnLogin,
    OwnToken,
    Participant,
    ResyncRequired,
    Window,
)
from tests.world.own.rows import NOW

MAX = "max@kunde.example"


def mail(there: str, **fields: Any) -> OwnChange:
    return OwnChange(
        **{
            "there": there,
            "kind": "mail",
            "title": f"About {there}",
            "starts_at": NOW - dt.timedelta(days=1),
            "people": (Participant(MAX, "Max", "from"),),
            **fields,
        }
    )


@dataclass
class Feed:
    size: int = 2
    there: dict[str, OwnChange] = field(default_factory=dict)
    log: list[str] = field(default_factory=list)
    #: The token each call began with, and with which login and window.
    began: list[dict[str, Any] | None] = field(default_factory=list)
    logins: list[OwnLogin] = field(default_factory=list)
    windows: list[Window] = field(default_factory=list)
    #: Runs before page n of a call, counted from 0: raises, or changes something.
    before: Callable[[int], Any] | None = None
    #: Yielded without a token after it, before `before` of the next page is run.
    ahead: list[Any] = field(default_factory=list)
    #: Tokens from before this many changes are no longer taken.
    expired: int = 0
    now: int = 0
    most: int = 0

    def put(self, *changes: OwnChange) -> None:
        for change in changes:
            self.there[change.there] = change
            self.log.append(change.there)

    def change(self, there: str, **fields: Any) -> None:
        self.put(replace(self.there[there], **fields))

    def drop(self, *there: str, quietly: bool = False) -> None:
        for one in there:
            del self.there[one]
            if not quietly:
                self.log.append(one)

    async def changes(
        self, login: OwnLogin, token: dict[str, Any] | None, window: Window
    ) -> AsyncIterator[OwnChange | OwnGone | OwnToken]:
        self.began.append(token)
        self.logins.append(login)
        self.windows.append(window)
        self.now += 1
        self.most = max(self.most, self.now)
        try:
            at = dict(token or {"after": "", "log": len(self.log)})
            page = 0
            while True:
                if self.before is not None:
                    made = self.before(page)
                    if asyncio.iscoroutine(made):
                        await made
                page += 1
                if at["log"] < self.expired:
                    raise ResyncRequired
                if "after" in at:
                    left = sorted(one for one in self.there if one > at["after"])
                    for one in left[: self.size]:
                        yield self.there[one]
                    if len(left) > self.size:
                        at["after"] = left[self.size - 1]
                    else:
                        del at["after"]
                    last = "after" not in at and at["log"] == len(self.log)
                else:
                    changed = self.log[at["log"] :][: self.size]
                    for one in changed:
                        yield self.there.get(one) or OwnGone(one)
                    at["log"] += len(changed)
                    last = at["log"] == len(self.log)
                yield OwnToken(dict(at))
                for item in self.ahead:
                    yield item
                if last:
                    return
        finally:
            self.now -= 1
