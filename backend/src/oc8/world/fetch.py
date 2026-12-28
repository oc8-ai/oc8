"""One page of records of a source, through its capa's own bridge and without a
run.

Core builds the whole request: the declared list tool, fields and fixed
arguments, and last what the entity leaves out. The answer is data from outside.
It is a whole page or an error, never less than a page that looks like one, and
nothing the system said leaves this module but the records asked for.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import time
import uuid
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final, Literal

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agent import mcp_pool
from oc8.agent.mcp_client import McpToolError
from oc8.connections.access import ConnectionRequired
from oc8.connections.integrations import Integration, integration_enabled, integration_of_row
from oc8.connections.runtime_env import launch_with_login, pool_launch
from oc8.credentials.errors import CredentialCheckFailed
from oc8.credentials.service import CredentialFieldNotSet, test_credential
from oc8.data_rights.touched import system_key
from oc8.db.session import lendable, lent, tenant_session
from oc8.guardrails.lookup import DeadlinePassed, within_deadline
from oc8.oauth.errors import OAuthBusy, OAuthReauthRequired
from oc8.secrets.service import SecretNotFound
from oc8.world.contract import complete_filter, either
from oc8.world.joins import Key
from oc8.world.problems import WorldProblem
from oc8.world.sources import (
    Login,
    SourceRefused,
    connection_of,
    fits,
    mapped,
    place_of,
    stored_login,
)
from oc8.world.translate import keys_of_waiting

if TYPE_CHECKING:
    from oc8.world.contract import EntityDecl, PageDecl, QueryDecl, WorldDecl

logger = logging.getLogger(__name__)

#: The most one page may take, the start of the bridge, a second try and a check
#: of the login included.
PAGE_TIMEOUT_S: Final = 30.0
#: How long a kind is asked for without its optional fields: the system may be
#: updated, and then has them.
WITHOUT_OPTIONAL_FOR: Final = dt.timedelta(days=7)


class SourceUnavailable(WorldProblem):
    """The system cannot be asked now, or not under this place."""


class LoginRefused(WorldProblem):
    """The login does not work, or may not read this kind of record."""


class Incomplete(WorldProblem):
    """The answer is not the whole page, so nothing may be concluded from it."""


class _Refused(Exception):
    """The tool refused the call. Why, only its text says, which stays there. Not
    `clearly`: its system may as well have been away or too slow."""

    def __init__(self, *, clearly: bool = False) -> None:
        super().__init__()
        self.clearly = clearly


@dataclass(frozen=True)
class Page:
    #: Each with its `id` and every field that was asked for, and no other.
    records: list[dict[str, Any]]
    #: How many there are in all, this page included.
    total: int


class LoginCheck:
    """Whether the login works, found out once and only when a call was refused:
    one for a whole pass, or preview, over the kinds of a source."""

    def __init__(self) -> None:
        self._done = False
        self._problem: SourceUnavailable | LoginRefused | None = None

    async def require(
        self, db: AsyncSession, login: Login, *, deadline: float, ends_session: bool = False
    ) -> None:
        """Raise if the login is why the call was refused. `ends_session`: see
        `test_credential`."""
        if not self._done:
            # Not finished in time is no result: the next one asks again.
            self._problem = await _problem_of(db, login, deadline, ends_session)
            self._done = True
        if self._problem is not None:
            raise type(self._problem)(self._problem.code)


async def _problem_of(
    db: AsyncSession, login: Login, deadline: float, ends_session: bool
) -> SourceUnavailable | LoginRefused | None:
    if not isinstance(login, m.Credential):
        # A sign-in has just been renewed for the launch: that is all there is.
        return None
    left = deadline - time.monotonic()
    if left <= 0:
        raise SourceUnavailable("no_answer")
    try:
        await test_credential(
            db,
            tenant_id=login.tenant_id,
            credential_id=login.id,
            log_text=False,
            # It would hold the login's row until the caller is through.
            record=False,
            within_s=left,
            ends_session=ends_session,
        )
    except TimeoutError:
        raise SourceUnavailable("no_answer") from None
    except CredentialFieldNotSet:
        return LoginRefused("login_incomplete")
    except CredentialCheckFailed as exc:
        # It works, but nothing is open to it.
        if exc.reason == "nothing_allowed":
            return None
        if exc.reason == "auth":
            return LoginRefused("login_refused")
        # Nobody refused it: a proxy's error page reads as `invalid`.
        return SourceUnavailable("unreachable")
    return None


async def _own_check(login: Login, deadline: float) -> None:
    """`LoginCheck` once, in a session of its own that holds nothing meanwhile."""
    async with tenant_session(login.tenant_id) as db:
        await LoginCheck().require(db, login, deadline=deadline, ends_session=True)


async def fetch_page(
    db: AsyncSession,
    source: m.WorldSource,
    entity: str,
    *,
    login: Login,
    where: Sequence[Any],
    order: str,
    offset: int,
    limit: int,
    check: LoginCheck | None = None,
    deadline: float | None = None,
    times_only: bool = False,
) -> Page:
    """`login`: the source's own (`sources.login_of`), or the own one of the
    person who asks, who then is who the session acts for. `where` is a complete
    filter in the source's form; one that tests an optional field may be sent only
    while `may_test` says so. Raises `SourceUnavailable`, `LoginRefused` or
    `Incomplete`, each with a code of `world.problems`.

    `check`: the one of the pass this page belongs to. `deadline`
    (`time.monotonic`): when the caller wants to be through; the page has at most
    `PAGE_TIMEOUT_S` anyway, and `no_answer` is raised for either. `times_only`:
    the records have nothing but their id and change time.

    What the login turns out not to know is noted on `source`, which the caller
    stores, also after `Incomplete`."""
    ends = time.monotonic() + PAGE_TIMEOUT_S
    ends = ends if deadline is None else min(ends, deadline)
    conn, world, integration = await _ready(db, source, login)
    decl = world.entities[entity]
    if not 1 <= limit <= world.page.size or offset < 0:
        raise ValueError(f"limit has to be within 1 and {world.page.size}, offset not negative")
    tested = {condition[0] for condition, _ in complete_filter(where)}
    # Nothing optional is asked for with the times alone, and nothing learnt.
    without = lacks_optional(source, entity) or times_only
    if lacks_optional(source, entity) and tested & set(decl.optional):
        raise ValueError(f"the source has no {sorted(tested & set(decl.optional))}")
    launch = await _launch(db, conn, integration, login)

    async def ask(fields: list[str], where: Sequence[Any], limit: int, offset: int) -> Page:
        asked = ["id", *fields]
        arguments = world.page.arguments(
            entity,
            fields=asked,
            # Last, so that it can only narrow.
            where=[*where, *decl.leave_out],
            order=order,
            limit=limit,
            offset=offset,
        )
        arguments |= world.page.fixed
        text = await _call(conn, launch, world.list_tool, arguments, deadline=ends)
        # The address may have changed while the system answered.
        await _ready(db, source, login)
        return _page(text, world.page, asked, limit=limit, offset=offset)

    def learn(refused_at: dict[str, str]) -> None:
        # What one person may not see says nothing of the organisation's login.
        if login.owner_member_id is None:
            others = {kind: at for kind, at in source.without_optional.items() if kind != entity}
            source.without_optional = {**others, **refused_at}

    try:
        fields = decl.required_fields if without else decl.fields
        page = await ask([decl.changed] if times_only else fields, where, limit, offset)
    except _Refused:
        pass
    else:
        if not without and entity in source.without_optional:
            learn({})
        return page
    # The system being away, or the login refused, comes as such a refusal too.
    await (check or LoginCheck()).require(db, login, deadline=ends)
    if without or not decl.optional:
        raise LoginRefused("kind_not_readable")
    testable = not tested & set(decl.optional)
    try:
        if testable:
            page = await ask(decl.required_fields, where, limit, offset)
        else:
            await ask(decl.required_fields, [], 1, 0)
    except _Refused:
        raise LoginRefused("kind_not_readable") from None
    # The first refusal may have been a fault that has passed.
    try:
        whole = await ask(decl.fields, where, limit, offset)
    except _Refused:
        learn({entity: dt.datetime.now(dt.UTC).isoformat()})
    else:
        learn({})
        return whole
    if not testable:
        raise Incomplete("incomplete")
    return page


#: The id of no record, asked about where there is nothing to ask.
NO_RECORD: Final = str(2**31 - 1)
#: The filter that holds for no record.
NOTHING: Final[Sequence[Any]] = (["id", "in", [int(NO_RECORD)]],)


@dataclass(frozen=True)
class Question:
    """Which records of one kind a person's own login shows: those that one of `any_of`
    holds for, the first `most` in `order`. A filter on a field of the map that the login
    may not read is left out for it: what it finds would tell of the field."""

    source: m.WorldSource
    login: Login
    entity: str
    any_of: Sequence[Sequence[Any]]
    order: str = "id"
    most: int = 1000
    #: Whether there is more (`Shown.more`) is said also where something was left out.
    exact: bool = False

    def where(self, decl: EntityDecl, fields: Collection[str]) -> list[Any]:
        """The filter for a login that may read `fields`. With nothing left to ask for it
        finds no record: that it is asked at all must tell nothing."""
        return either(self._left(decl, fields) or [NOTHING])

    def lacks(self, decl: EntityDecl, fields: Collection[str]) -> bool:
        """Whether it leaves something out that it has to say."""
        return self.exact and len(self._left(decl, fields)) < len(self.any_of)

    def _left(self, decl: EntityDecl, fields: Collection[str]) -> list[Sequence[Any]]:
        closed = set(decl.fields) - set(fields)
        tested = [{test[0] for test in one if isinstance(test, list)} for one in self.any_of]
        return [one for one, names in zip(self.any_of, tested, strict=True) if not names & closed]


#: How much of a record a login may read: every field the map has, all but the
#: optional ones, or only which record it is (`EntityDecl.name_fields`).
Level = Literal["whole", "required", "bare"]


@dataclass(frozen=True)
class Shown:
    #: None: nothing of this kind is open to the login.
    level: Level | None
    ids: frozenset[str] = frozenset()
    #: False: there are more, which nobody could be asked about in time.
    complete: bool = True
    #: There are more than `most`, or there may be (`Question.exact`).
    more: bool = False
    #: The keys of those that come into the map only when another names them.
    waiting: frozenset[Key] = frozenset()


async def open_sessions(
    db: AsyncSession,
    logins: Mapping[uuid.UUID, tuple[m.WorldSource, Login, str]],
    *,
    deadline: float,
    checks_login: bool = False,
) -> dict[uuid.UUID, str]:
    """Open a session for each of these logins that has none, all at the same time, so
    that no question pays for it. Returns the sources that did not come to one by
    `deadline`, and why (`world.problems`). The kind of record named with a login is one it
    is asked about: a system signs somebody in with their first call. `checks_login`: where
    that is refused, find out at once whether the login is why, so that it is not tried any
    further. As `look`, it asks without a connection to the database."""
    bound = await lendable(db)
    failed: dict[uuid.UUID, str] = {}
    ready: dict[uuid.UUID, tuple[m.McpConnection, WorldDecl, dict[str, Any]]] = {}
    for source_id, (source, login, _) in logins.items():
        try:
            conn, world, integration = await _ready(db, source, login)
            ready[source_id] = conn, world, await _launch(db, conn, integration, login)
        except WorldProblem as exc:
            logger.info("map: %s does not say what a login sees: %s", source_id, exc.code)
            failed[source_id] = exc.code

    async def one(source_id: uuid.UUID) -> None:
        conn, world, launch = ready[source_id]
        try:
            if not await within_deadline(mcp_pool.warm(conn.id, **launch), deadline):
                return
            arguments = world.page.arguments(
                logins[source_id][2], fields=["id"], where=NOTHING, order="id", limit=1
            )
            arguments |= world.page.fixed
            await _call(conn, launch, world.list_tool, arguments, deadline=deadline)
        except _Refused:
            # An answer, if the login works: this kind is not open to it.
            if checks_login:
                try:
                    await _own_check(logins[source_id][1], deadline)
                except LoginRefused as exc:
                    logger.info("map: %s does not say what a login sees: %s", source_id, exc.code)
                    failed[source_id] = exc.code
                except WorldProblem:
                    pass
        except WorldProblem as exc:
            logger.info("map: %s does not say what a login sees: %s", source_id, exc.code)
            failed[source_id] = exc.code
        except Exception as exc:
            logger.warning("map: no session for %s: %s", source_id, type(exc).__name__)
            failed[source_id] = "unreachable"

    async with lent(db, bound):
        await asyncio.gather(*(one(source_id) for source_id in ready))
    return failed


async def look(
    db: AsyncSession,
    questions: Sequence[Question],
    *,
    deadline: float,
    refused: set[uuid.UUID] | None = None,
) -> list[Shown | None]:
    """The answer to each, None where there is none by `deadline`. All are asked at
    the same time, and one page each unless the login is shown more: how long it takes
    tells nothing of the records it is not shown. Never raises for a system.

    What the organisation's login turned out not to know (`without_optional`) says
    nothing of this one: every field is asked for. `refused` gets the sources whose system
    does not take the login.

    `db` gives its connection back while the systems are asked, so its transaction ends:
    `NotLendable` for one that has written anything."""
    bound = await lendable(db)
    logins = {question.source.id: question.login for question in questions}
    by_source: dict[uuid.UUID, list[int]] = {}
    for n, question in enumerate(questions):
        by_source.setdefault(question.source.id, []).append(n)
    ready: dict[uuid.UUID, tuple[m.McpConnection, WorldDecl, dict[str, Any]]] = {}
    for source_id, asked in by_source.items():
        login = logins[source_id]
        try:
            conn, world, integration = await _ready(db, questions[asked[0]].source, login)
            ready[source_id] = conn, world, await _launch(db, conn, integration, login)
        except WorldProblem as exc:
            logger.info("map: %s does not say what a login sees: %s", source_id, exc.code)

    async def ask(n: int, level: Level) -> Shown | _Refused | WorldProblem:
        question = questions[n]
        conn, world, launch = ready[question.source.id]
        decl, size = world.entities[question.entity], world.page.size
        fields = {
            "whole": decl.fields,
            "required": decl.required_fields,
            "bare": decl.name_fields,
        }[level]
        where = question.where(decl, fields)
        shown: list[str] = []
        waiting: set[Key] = set()
        while True:
            arguments = world.page.arguments(
                question.entity,
                fields=["id", *fields],
                where=[*where, *decl.leave_out],
                order=question.order,
                limit=size,
                offset=len(shown),
            )
            arguments |= world.page.fixed
            try:
                text = await _call(conn, launch, world.list_tool, arguments, deadline=deadline)
                page = _page(text, world.page, ["id", *fields], limit=size, offset=len(shown))
            except (_Refused, WorldProblem) as exc:
                # What came before is an answer all the same.
                so_far = Shown(level, frozenset(shown), complete=False, waiting=frozenset(waiting))
                return so_far if shown else exc
            shown += [str(record["id"]) for record in page.records]
            waiting |= {key for record in page.records for key in keys_of_waiting(decl, record)}
            if len(shown) >= min(page.total, question.most):
                more = page.total > len(shown) or question.lacks(decl, fields)
                return Shown(level, frozenset(shown), more=more, waiting=frozenset(waiting))

    def entity_of(n: int) -> EntityDecl:
        return ready[questions[n].source.id][1].entities[questions[n].entity]

    answers: list[Shown | None] = [None] * len(questions)
    left = [n for source_id in ready for n in by_source[source_id]]
    # What failed unclearly may be the fault of an optional field: tried once without.
    retried: set[int] = set()
    levels: tuple[Level, ...] = ("whole", "required", "bare")
    async with lent(db, bound):
        for level in levels:
            # Without optional fields that would be the first question again.
            same = {n for n in left if level == "required" and not entity_of(n).optional}
            left += retried if level == "required" else ()
            now = [n for n in left if n not in same]
            found = await asyncio.gather(*(ask(n, level) for n in now))
            closed = sorted(same)
            for n, answer in zip(now, found, strict=True):
                if isinstance(answer, Shown):
                    answers[n] = answer
                    continue
                if level == "whole" and entity_of(n).optional and _is_unclear(answer):
                    retried.add(n)
                    continue
                if n in retried:
                    continue
                # Also where it was refused before with more fields: that this kind is not
                # open is known only when the last try was refused.
                is_refusal = isinstance(answer, _Refused) and answer.clearly
                answers[n] = Shown(None) if is_refusal else None
                if is_refusal or isinstance(answer, Incomplete):
                    closed.append(n)
            if level == "whole":
                # A login that shows one kind works.
                works = {questions[n].source.id for n, a in enumerate(answers) if a and a.level}
                for source_id in {questions[n].source.id for n in closed} - works:
                    try:
                        await _own_check(logins[source_id], deadline)
                    except WorldProblem as exc:
                        code = exc.code
                        logger.info("map: %s does not say what a login sees: %s", source_id, code)
                        if refused is not None and code == "login_refused":
                            refused.add(source_id)
                        closed = [n for n in closed if questions[n].source.id != source_id]
                        retried.difference_update(by_source[source_id])
                        for n in by_source[source_id]:
                            answers[n] = None
            left = closed
    for source_id in ready:
        # The address may have changed while the system answered.
        try:
            await _ready(db, questions[by_source[source_id][0]].source, logins[source_id])
        except WorldProblem:
            for n in by_source[source_id]:
                answers[n] = None
    return answers


def _is_unclear(answer: _Refused | WorldProblem) -> bool:
    return isinstance(answer, _Refused) and not answer.clearly


def query_arguments(
    world: WorldDecl, query: QueryDecl, record_ids: Sequence[int | str]
) -> dict[str, Any]:
    """The call a declared query with the list tool is, before core narrows it: one
    page, with the id of every record."""
    page = world.page
    arguments = query.call_arguments(record_ids)
    fields = arguments.get(page.fields) or world.entities[query.entity].fields
    limit = arguments.get(page.limit)
    return arguments | {
        page.fields: ["id", *(name for name in fields if name != "id")],
        page.limit: min(limit, page.size) if type(limit) is int and limit > 0 else page.size,
        page.offset: 0,
    }


@dataclass(frozen=True)
class DeclaredCall:
    """A declared query, ready to be sent."""

    source: m.WorldSource
    login: Login
    conn: m.McpConnection
    #: The login's secrets are in it.
    launch: dict[str, Any] = field(repr=False)
    page: PageDecl
    tool: str
    arguments: dict[str, Any]
    ends: float


async def prepared(
    db: AsyncSession,
    source: m.WorldSource,
    query: QueryDecl,
    *,
    login: Login,
    record_ids: Sequence[int | str],
) -> DeclaredCall:
    """The call that finds what a declared query asks of these records, with `login`,
    for the one person who may use it. Not the `fixed` arguments of the map's own
    pages: it finds what a call of theirs would. Raises as `fetch_page`."""
    ends = time.monotonic() + PAGE_TIMEOUT_S
    conn, world, integration = await _ready(db, source, login)
    launch = await _launch(db, conn, integration, login)
    page = world.page
    arguments = query_arguments(world, query, record_ids)
    # Last, so that it can only narrow.
    where = [*arguments[page.filter], *world.entities[query.entity].leave_out]
    asked = arguments | {page.filter: where}
    return DeclaredCall(source, login, conn, launch, page, query.tool, asked, ends)


async def answer_to(call: DeclaredCall) -> Page:
    """What the system answers, without a database session meanwhile. Raises as
    `fetch_page`, marked where the call never went out (`mcp_pool`); nothing is
    stored."""
    source, login, page, asked = call.source, call.login, call.page, call.arguments
    try:
        text = await _call(call.conn, call.launch, call.tool, asked, deadline=call.ends)
    except _Refused as exc:
        await _own_check(login, call.ends)
        if not exc.clearly:
            raise SourceUnavailable("unreachable") from None
        raise LoginRefused("kind_not_readable") from None
    async with tenant_session(source.tenant_id) as db:
        # The address may have changed while the system answered. The login as it is
        # now: the one of the call is of a session that is gone.
        if (stored := await stored_login(db, source.tenant_id, login)) is None:
            raise LoginRefused("login_missing")
        await _ready(db, source, stored)
    return _page(text, page, asked[page.fields], limit=asked[page.limit], offset=0)


def lacks_optional(source: m.WorldSource, entity: str) -> bool:
    """Whether the kind is asked for without its optional fields for now."""
    refused_at = source.without_optional.get(entity)
    if refused_at is None:
        return False
    return dt.datetime.now(dt.UTC) - dt.datetime.fromisoformat(refused_at) < WITHOUT_OPTIONAL_FOR


def may_test(
    source: m.WorldSource, entity: str, decl: EntityDecl, condition: Sequence[Sequence[Any]]
) -> bool:
    """Whether the source can be asked for the records `condition` holds for."""
    tested = {test[0] for test in condition}
    return not (tested & set(decl.optional) and lacks_optional(source, entity))


async def _ready(
    db: AsyncSession, source: m.WorldSource, login: Login
) -> tuple[m.McpConnection, WorldDecl, Integration]:
    """The connection as stored now, if it may be asked with the login as stored
    now, and both still lead to where the source's rows come from."""
    await db.flush()
    try:
        conn = await connection_of(db, source.tenant_id, source.connection_id)
    except SourceRefused:
        raise SourceUnavailable("unknown_connection") from None
    # Not asked: whether it is marked connected. A shipped tool's row is not
    # until somebody tests it, and the page is the test.
    declared, integration = mapped(conn), integration_of_row(conn)
    if declared is None or integration is None:
        raise SourceUnavailable("no_map")
    if not await integration_enabled(db, integration):
        raise SourceUnavailable("not_enabled")
    # Read into the object the caller holds.
    if await stored_login(db, source.tenant_id, login) is None:
        raise LoginRefused("login_missing")
    if not fits(login, provider=integration.provider, credential_type=integration.credential_type):
        raise LoginRefused("wrong_login")
    if (system_key(conn), place_of(conn, login)) != (source.system_key, source.target):
        raise SourceUnavailable("place_changed")
    return conn, declared[1], integration


async def _launch(
    db: AsyncSession, conn: m.McpConnection, integration: Integration, login: Login
) -> dict[str, Any]:
    try:
        launch = await launch_with_login(db, conn=conn, integration=integration, login=login)
    except ConnectionRequired as exc:
        if exc.reason == "update_required":
            raise SourceUnavailable("update_required") from None
        raise LoginRefused("login_incomplete") from None
    except SecretNotFound:
        raise LoginRefused("login_incomplete") from None
    except OAuthReauthRequired:
        raise LoginRefused("login_refused") from None
    except OAuthBusy:
        raise SourceUnavailable("busy") from None
    except SQLAlchemyError:
        raise
    except Exception as exc:
        logger.warning("map: no launch for %s: %s", conn.id, type(exc).__name__)
        raise SourceUnavailable("unreachable") from None
    return pool_launch(conn, launch)


async def _call(
    conn: m.McpConnection,
    launch: dict[str, Any],
    tool: str,
    arguments: dict[str, Any],
    *,
    deadline: float,
) -> str:
    if time.monotonic() >= deadline:
        raise mcp_pool.mark_not_reached(SourceUnavailable("no_answer"))
    try:
        return await within_deadline(
            mcp_pool.call(
                conn.id,
                tool=tool,
                arguments=arguments,
                files=None,
                read=True,
                system=conn.name,
                **launch,
            ),
            deadline,
        )
    except mcp_pool.McpThrottled as exc:
        raise _as_sent(exc, SourceUnavailable("busy")) from None
    except McpToolError as exc:
        raise _Refused(clearly=exc.refused) from None
    except (DeadlinePassed, TimeoutError):
        logger.warning("map: %s did not answer in time", conn.id)
        raise SourceUnavailable("no_answer") from None
    except Exception as exc:
        logger.warning("map: %s was not reached: %s", conn.id, type(exc).__name__)
        raise _as_sent(exc, SourceUnavailable("unreachable")) from None


def _as_sent(exc: Exception, problem: WorldProblem) -> BaseException:
    """`problem` for `exc`, which says whether the call went out."""
    return mcp_pool.mark_not_reached(problem) if mcp_pool.never_reached_the_tool(exc) else problem


def _page(text: Any, decl: PageDecl, asked: Sequence[str], *, limit: int, offset: int) -> Page:
    try:
        answer = json.loads(text)
    except (TypeError, ValueError):
        raise Incomplete("incomplete") from None
    if not isinstance(answer, dict) or any(answer.get(name) for name in decl.incomplete):
        raise Incomplete("incomplete")
    records, total = answer.get(decl.records), answer.get(decl.total)
    if not isinstance(records, list) or type(total) is not int or total < 0:
        raise Incomplete("incomplete")
    if len(records) != min(limit, max(0, total - offset)):
        raise Incomplete("incomplete")
    whole = [_record(record, asked) for record in records]
    # As they are stored. One twice hides another that is missing.
    if len({str(record["id"]) for record in whole}) != len(whole):
        raise Incomplete("incomplete")
    return Page(whole, total)


def _record(record: Any, asked: Sequence[str]) -> dict[str, Any]:
    """The fields asked for: one the source adds has no released area."""
    if not isinstance(record, dict) or any(name not in record for name in asked):
        raise Incomplete("incomplete")
    known = record["id"]
    if not isinstance(known, int | str) or isinstance(known, bool) or known == "":
        raise Incomplete("incomplete")
    return {name: record[name] for name in asked}
