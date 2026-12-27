"""What the feeds ask Microsoft Graph with.

Only what a feed names is taken out of an answer (`keep`), before anything else sees it:
Graph sends the text of appointments along. An error holds a status and a code, never
what Graph wrote, nor does it lead back to where that was at hand."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import re
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from itertools import islice
from typing import Any, Final
from urllib.parse import urlsplit

import httpx
from opentelemetry.instrumentation.utils import suppress_http_instrumentation

from oc8.observability import get_tracer
from oc8.world.own.contract import (
    MOST_PEOPLE,
    Busy,
    LoginRefused,
    NoMailbox,
    Participant,
    ResyncRequired,
    Role,
    ScopeMissing,
)
from own.answer import Kept

GRAPH: Final = "https://graph.microsoft.com/v1.0"
#: Of one answer, after its long texts and lists were cut (`answer`).
MOST_BYTES = 10 * 1024 * 1024
#: Entries of a page that is asked for again, as it was longer than that.
_FEWER: Final = (5, 1)
_AT_ONCE: Final = 16384
_CODE: Final = re.compile(r"[A-Za-z0-9_.]{1,64}")
#: Graph no longer knows where a link goes on. Compared in lower case.
_LOST: Final = frozenset({"syncstatenotfound", "syncstateinvalid", "resyncrequired"})
#: The account has no Exchange mailbox.
_NO_MAILBOX: Final = frozenset({"mailboxnotenabledforrestapi", "mailboxnotsupportedforrestapi"})
#: How Teams refuses an account without a license for it, beside the code `Forbidden`. Seen
#: with other calls of it; for a list of chats nothing is documented.
_NO_LICENSE: Final = "failed to get license information for the user"
#: Not our turn. Without a time to wait core knows one.
_BUSY: Final = frozenset({429, 503, 504})


type _Slim = Callable[[dict[str, Any]], dict[str, Any]]


class GraphFailed(Exception):
    """Graph cannot be read now."""


class Answered(GraphFailed):
    """With a status that is an error."""


class NoLicense(ScopeMissing):
    """For Teams. To whoever does not ask for that, a refusal like any other."""


class TooLong(GraphFailed):
    """An answer of more than `MOST_BYTES`."""


class NotTaken(Answered):
    """What was asked for is none."""


class NotThere(NotTaken):
    """What was asked for by its id is gone."""


class Unreadable(GraphFailed):
    """Graph does not hand over this one, though it does the others."""


@dataclass(frozen=True)
class Page:
    items: list[dict[str, Any]] = field(repr=False)
    #: Where it goes on, None if nowhere, and whether that is where the changes begin.
    link: str | None = field(default=None, repr=False)
    up_to_date: bool = False


class Graph:
    def __init__(self, client: httpx.AsyncClient, token: str) -> None:
        self._client = client
        self._headers = {"Authorization": f"Bearer {token}"}

    async def page(
        self,
        url: str,
        keep: Collection[str],
        params: Mapping[str, str] | None = None,
        *,
        size: int,
        prefer: Collection[str] = (),
        slim: _Slim | None = None,
    ) -> Page:
        """`slim`: takes out of each object what must not be held, while it is parsed."""
        for fewer in (size, *_FEWER):
            wanted = ", ".join([*prefer, f"odata.maxpagesize={fewer}"])
            if params is not None and "$top" in params:
                params = {**params, "$top": str(min(size, fewer))}
            try:
                answer = await self._get("page", url, params, wanted, slim)
                break
            except TooLong:
                continue
        else:
            raise TooLong
        items = answer.get("value")
        if not isinstance(items, list):
            # It may be a text.
            del answer, items
            raise GraphFailed("no list")
        kept = [_kept(item, keep) for item in items if isinstance(item, dict)]
        for name, up_to_date in (("@odata.deltaLink", True), ("@odata.nextLink", False)):
            if name in answer:
                return Page(kept, _to_graph(answer[name]), up_to_date)
        return Page(kept)

    async def follow(
        self,
        link: str,
        keep: Collection[str],
        *,
        size: int,
        prefer: Collection[str] = (),
        slim: _Slim | None = None,
    ) -> Page:
        """The page a stored link leads to. That it no longer does, Graph has no fixed way
        to say. Trying it again would never end, a new reading does."""
        try:
            return await self.page(link, keep, size=size, prefer=prefer, slim=slim)
        except NotTaken:
            raise ResyncRequired from None

    async def one(
        self, url: str, keep: Collection[str], params: Mapping[str, str], prefer: str = ""
    ) -> dict[str, Any]:
        """One by its id. That it cannot be read must not stop all the others."""
        try:
            return _kept(await self._get("one", url, params, prefer), keep)
        except NotThere:
            raise
        except (Answered, ScopeMissing, TooLong):
            raise Unreadable from None

    async def me(self) -> str:
        """The id of whose login this is, without regard to case."""
        said = await self._get("one", f"{GRAPH}/me", {"$select": "id"}, "")
        if not (id_ := text(said.get("id"))):
            raise GraphFailed("no id")
        return id_.casefold()

    async def _get(
        self,
        kind: str,
        url: str,
        params: Mapping[str, str] | None,
        prefer: str,
        slim: _Slim | None = None,
    ) -> dict[str, Any]:
        headers = {**self._headers, **({"Prefer": prefer} if prefer else {})}
        # An address names mails and says where a mailbox has got to: none in a trace.
        span = get_tracer().start_as_current_span(
            f"own.graph.{kind}", record_exception=False, set_status_on_exception=False
        )
        url, said, failed = _to_graph(url), Kept(3 if kind == "page" else 1), ""
        is_cancelled, body = False, None
        with span, suppress_http_instrumentation():
            try:
                status, said_with = await self._answer(url, params, headers, said)
                if len(said.kept) <= MOST_BYTES:
                    body = await asyncio.to_thread(_parsed, said, slim)
            except httpx.HTTPError as exc:
                failed = type(exc).__name__
            except asyncio.CancelledError:
                is_cancelled = True
        # What is raised from here on is raised outside of any `except`: it would lead to
        # the error before it, and that to what was being read.
        if is_cancelled:
            del said, body
            raise asyncio.CancelledError
        if failed or len(said.kept) > MOST_BYTES:
            del said
            raise GraphFailed(failed) if failed else TooLong
        if status != 200:
            refusal = _refusal(status, said_with, body)
            del said, body
            raise refusal
        if not isinstance(body, dict):
            del said, body
            raise GraphFailed("no JSON object")
        return body

    async def _answer(
        self,
        url: str,
        params: Mapping[str, str] | None,
        headers: Mapping[str, str],
        said: Kept,
    ) -> tuple[int, Mapping[str, str]]:
        """Into `said`. It stops where that is more than `MOST_BYTES`."""
        async with self._client.stream("GET", url, params=params, headers=headers) as answer:
            async for part in answer.aiter_bytes():
                for start in range(0, len(part), _AT_ONCE):
                    said.feed(part[start : start + _AT_ONCE])
                    if len(said.kept) > MOST_BYTES:
                        return answer.status_code, answer.headers
                    # Others get their turn, however fast it comes.
                    await asyncio.sleep(0)
        return answer.status_code, answer.headers


def _parsed(said: Kept, slim: _Slim | None) -> Any:
    """None: it is no JSON."""
    try:
        return json.loads(bytes(said.kept), object_hook=slim)
    except (ValueError, RecursionError):
        return None


def _kept(item: Mapping[str, Any], keep: Collection[str]) -> dict[str, Any]:
    return {name: item[name] for name in keep if name in item}


def _to_graph(link: Any) -> str:
    """The link, if it leads to Graph: the token goes along."""
    parts = urlsplit(link) if isinstance(link, str) else None
    if (
        parts is None
        or (parts.scheme, parts.netloc) != ("https", "graph.microsoft.com")
        or not parts.path.startswith("/v1.0/")
    ):
        raise GraphFailed("a link that leads elsewhere")
    return str(link)


def _refusal(status: int, headers: Mapping[str, str], body: Any) -> Exception:
    try:
        code = body["error"]["code"]
    except (KeyError, TypeError):
        code = ""
    if not isinstance(code, str) or not _CODE.fullmatch(code):
        code = ""
    if status == 410 or code.lower() in _LOST:
        return ResyncRequired()
    if status in _BUSY:
        return Busy(_pause(headers.get("Retry-After", "")))
    if status == 401:
        return LoginRefused()
    if code.lower() in _NO_MAILBOX:
        return NoMailbox()
    if status == 403:
        if code == "Forbidden" and _NO_LICENSE in text(body["error"].get("message")).lower():
            return NoLicense()
        return ScopeMissing()
    kind = {400: NotTaken, 404: NotThere}.get(status, Answered)
    return kind(f"{status} {code}".strip())


def _pause(said: str) -> float | None:
    """Seconds, or a date."""
    try:
        return max(0.0, float(said))
    except ValueError:
        pass
    try:
        until = parsedate_to_datetime(said)
        return max(0.0, (until - dt.datetime.now(dt.UTC)).total_seconds())
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------------- what is in an item


def text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def web(value: Any) -> str | None:
    return value if isinstance(value, str) and value.startswith("https://") else None


def participant(recipient: Any, role: Role) -> Participant | None:
    """Of `{"emailAddress": {"name", "address"}}`, None if it says neither."""
    said = recipient.get("emailAddress") if isinstance(recipient, dict) else None
    if not isinstance(said, dict):
        return None
    mail, name = text(said.get("address")) or None, text(said.get("name")) or None
    return Participant(mail, name, role) if mail or name else None


def participants(recipients: Any, role: Role) -> list[Participant]:
    """As many as core keeps."""
    listed = recipients if isinstance(recipients, list) else []
    found = (who for one in listed if (who := participant(one, role)) is not None)
    return list(islice(found, MOST_PEOPLE))


def moment(said: Any) -> dt.datetime:
    """An ISO time. One without a zone is in UTC, as was asked for."""
    if not isinstance(said, str):
        raise ValueError("no time")
    when = dt.datetime.fromisoformat(said)
    return when if when.tzinfo is not None else when.replace(tzinfo=dt.UTC)


def iso(when: dt.datetime) -> str:
    return when.astimezone(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
