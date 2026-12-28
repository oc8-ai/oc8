"""A member's own login that its system refused. What asks with it while its member is away
does not try it again until it is changed: each try is a failed sign-in, and enough of them
lock the account. As with a feed that is paused (`own.sync`), `gone.login_edited` ends it."""

from __future__ import annotations

import datetime as dt

from sqlalchemy import update

from oc8 import models as m
from oc8.db.session import tenant_session
from oc8.world.own.gone import Login


def is_refused(login: Login) -> bool:
    if isinstance(login, m.Credential):
        return login.refused_at is not None
    return login.status != "active"


async def note_refused(login: Login, asked_at: dt.datetime) -> None:
    """`asked_at`: its `updated_at` before it was asked with, as asking reads the login anew.
    One that was changed since then was not refused. A sign-in says it by its status, which
    renewing its token has stored."""
    if not isinstance(login, m.Credential):
        return
    row = m.Credential
    async with tenant_session(login.tenant_id) as db:
        await db.execute(
            update(row)
            .where(row.id == login.id, row.updated_at == asked_at)
            .values(refused_at=dt.datetime.now(dt.UTC), updated_at=row.updated_at)
        )


__all__ = ["is_refused", "note_refused"]
