"""One page of records of a source, through its capa's own bridge and without a
run.

Core builds the whole request: the declared list tool, fields and fixed
arguments, and last what the entity leaves out. The answer is data from outside.
It is a whole page or an error, never less than a page that looks like one, and
nothing the system said leaves this module but the records asked for.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agent import mcp_pool
from oc8.agent.mcp_client import McpToolError
from oc8.connections.access import ConnectionRequired
from oc8.connections.checks import classify_check_error
from oc8.connections.integrations import Integration, integration_enabled, integration_of_row
from oc8.connections.runtime_env import launch_with_login, pool_launch
from oc8.connections.tool_connection import RETIRED_KEY
from oc8.credentials.errors import CredentialCheckFailed
from oc8.credentials.service import CredentialFieldNotSet, test_credential
from oc8.data_rights.touched import system_key
from oc8.guardrails.lookup import DeadlinePassed, within_deadline
from oc8.oauth.errors import OAuthReauthRequired
from oc8.secrets.service import SecretNotFound
from oc8.world.contract import complete_filter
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

if TYPE_CHECKING:
    from oc8.world.contract import EntityDecl, PageDecl, WorldDecl

logger = logging.getLogger(__name__)

#: The most one page may take, the start of the bridge included.
PAGE_TIMEOUT_S: Final = 30.0


class SourceUnavailable(WorldProblem):
    """The system cannot be asked now, or not under this place."""


class LoginRefused(WorldProblem):
    """The login does not work, or may not read this kind of record."""


class Incomplete(WorldProblem):
    """The answer is not the whole page, so nothing may be concluded from it."""


class _Refused(Exception):
    """The tool refused the call. Why, only its text says, which stays there."""


@dataclass(frozen=True)
class Page:
    #: Each with its `id` and every field that was asked for, and no other.
    records: list[dict[str, Any]]
    #: How many there are in all, this page included.
    total: int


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
) -> Page:
    """`login`: the source's own (`sources.login_of`), or the own one of the
    person who asks, who then is who the session acts for. `where` is a complete
    filter in the source's form; one that tests an optional field may be sent only
    while `may_test` says so. Raises `SourceUnavailable`, `LoginRefused` or
    `Incomplete`, each with a code of `world.problems`.

    What the login turns out not to know is noted on `source`, which the caller
    stores, also after `Incomplete`."""
    conn, world, integration = await _ready(db, source, login)
    decl = world.entities[entity]
    if not 1 <= limit <= world.page.size or offset < 0:
        raise ValueError(f"limit has to be within 1 and {world.page.size}, offset not negative")
    tested = {condition[0] for condition, _ in complete_filter(where)}
    if entity in source.without_optional and tested & set(decl.optional):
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
        text = await _call(conn, launch, world.list_tool, {**arguments, **world.page.fixed})
        # The address may have changed while the system answered.
        await _ready(db, source, login)
        return _page(text, world.page, asked, limit=limit, offset=offset)

    without = entity in source.without_optional
    try:
        return await ask(decl.required_fields if without else decl.fields, where, limit, offset)
    except _Refused:
        pass
    # The system being away, or the login refused, comes as such a refusal too.
    await _check_login(db, login)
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
    if login.owner_member_id is None:
        source.without_optional = sorted({*source.without_optional, entity})
    if not testable:
        raise Incomplete("incomplete")
    return page


def may_test(
    source: m.WorldSource, entity: str, decl: EntityDecl, condition: Sequence[Sequence[Any]]
) -> bool:
    """Whether the source can be asked for the records `condition` holds for."""
    return entity not in source.without_optional or not {test[0] for test in condition} & set(
        decl.optional
    )


async def _ready(
    db: AsyncSession, source: m.WorldSource, login: Login
) -> tuple[m.McpConnection, WorldDecl, Integration]:
    """The connection as stored now, if it may be asked with the login as stored
    now, and both still lead to where the source's rows come from."""
    await db.flush()
    try:
        conn = await connection_of(db, source.tenant_id, source.connection_id)
    except SourceRefused:
        raise SourceUnavailable("not_connected") from None
    if not conn.connected or RETIRED_KEY in (conn.config or {}):
        raise SourceUnavailable("not_connected")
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
    except SQLAlchemyError:
        raise
    except Exception as exc:
        logger.warning("map: no launch for %s: %s", conn.id, type(exc).__name__)
        raise SourceUnavailable("unreachable") from None
    return pool_launch(conn, launch)


async def _call(
    conn: m.McpConnection, launch: dict[str, Any], tool: str, arguments: dict[str, Any]
) -> str:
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
            time.monotonic() + PAGE_TIMEOUT_S,
        )
    except mcp_pool.McpThrottled:
        raise SourceUnavailable("busy") from None
    except McpToolError:
        raise _Refused from None
    except DeadlinePassed:
        logger.warning("map: %s did not answer in time", conn.id)
        raise SourceUnavailable("unreachable") from None
    except Exception as exc:
        logger.warning("map: %s was not reached: %s", conn.id, type(exc).__name__)
        raise SourceUnavailable("unreachable") from None


async def _check_login(db: AsyncSession, login: Login) -> None:
    """Raise if the login is why a call was refused. A sign-in has just been
    renewed for the launch, which is all that can be checked of it."""
    if not isinstance(login, m.Credential):
        return
    try:
        await test_credential(db, tenant_id=login.tenant_id, credential_id=login.id, log_text=False)
    except CredentialFieldNotSet:
        raise LoginRefused("login_incomplete") from None
    except CredentialCheckFailed as exc:
        reason = exc.reason or classify_check_error(exc.internal)
        if reason in ("unreachable", "address_refused"):
            raise SourceUnavailable("unreachable") from None
        # It works, but nothing is open to it.
        if reason != "nothing_allowed":
            raise LoginRefused("login_refused") from None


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
    return Page(whole, total)


def _record(record: Any, asked: Sequence[str]) -> dict[str, Any]:
    """The fields asked for: one the source adds has no released area."""
    if not isinstance(record, dict) or any(name not in record for name in asked):
        raise Incomplete("incomplete")
    known = record["id"]
    if not isinstance(known, int | str) or isinstance(known, bool) or known == "":
        raise Incomplete("incomplete")
    return {name: record[name] for name in asked}
