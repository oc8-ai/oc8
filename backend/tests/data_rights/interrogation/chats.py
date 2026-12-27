"""Anna's Teams chats, from her sign-in on: she ticked that oc8 may list them. That she did
says that she uses Teams, which is as much hers as the chats are."""

from __future__ import annotations

import uuid
from typing import Final

from sqlalchemy import select

from oc8 import models as m
from oc8.db.session import bind_member
from oc8.oauth.providers import MICROSOFT_TOOL_SCOPES
from oc8.world.own.gone import login_edited
from oc8.world.own.sources import connected
from tests.data_rights.interrogation.world import Org
from tests.world.own.rows import login

#: What ticking the option adds to a sign-in (`optional_scopes.teams_chats`).
TICKED: Final = "Chat.ReadBasic"


async def signs_in(o: Org) -> uuid.UUID:
    """With Microsoft, as every member with a mailbox does. What it opens is read, and her
    chats are offered to her (`oauth._store_connection`)."""
    await o.capa("microsoft365")
    async with o.db() as db:
        row = await login(db, o.tenant, o.people["anna"], "anna@acme.test")
        row.scopes = list(MICROSOFT_TOOL_SCOPES)
        await connected(db, row)
    assert await states(o) == {"calendar": "filling", "mail": "filling", "teams": "offered"}
    return row.id


async def ticks_the_option(o: Org, login_id: uuid.UUID) -> None:
    """She signs in once more, for her chats as well."""
    async with o.db() as db:
        row = await db.get_one(m.OAuthConnection, login_id)
        row.scopes = [*row.scopes, TICKED]
        await login_edited(db, row)
    assert (await states(o))["teams"] == "filling"


async def states(o: Org) -> dict[str, str]:
    """Of her sources."""
    row = m.WorldOwnSource
    async with o.db() as db:
        await bind_member(db, o.people["anna"])
        found = await db.execute(select(row.feed, row.state))
        return dict(found.tuples().all())
