"""Best-effort delivery of a member notification: realtime, push, messenger.

Runs as a background task started after the notifying transaction committed
(`oc8.notifications.service`). Never raises: the notification row already
exists, and a slow or failing push service or messenger must not surface
anywhere. Push and messenger text is German, the app's default -- no
per-member language is stored.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.db.session import tenant_session
from oc8.notifications.push import send_push_to_members
from oc8.realtime.bus import get_event_bus

logger = logging.getLogger(__name__)

#: The most sensitive content a push notification carries. A push payload is
#: shown on a lock screen and relayed by the browser vendor's push service:
#: above this, push gets a neutral title and no body.
PUSH_CEILING = "internal"
_NEUTRAL_PUSH = "Neue Benachrichtigung in oc8"


async def deliver(
    *,
    tenant_id: uuid.UUID,
    member_ids: Sequence[uuid.UUID],
    kind: str,
    title: tuple[str, str],
    body: tuple[str, str],
    link: str,
    classification: str,
    messenger_text: str | None = None,
    neutral_text: str | None = None,
    neutral_link: str | None = None,
    push_body: str | None = None,
    messenger: bool = True,
    quiet_push: bool = False,
) -> None:
    members = list(member_ids)
    title_de, body_de = title[1], body[1]
    # Realtime first: the row is already committed, so the bell can refresh
    # now instead of waiting on a slow push service or messenger.
    try:
        await get_event_bus().publish_member_event(
            tenant_id, members, "notification.created", {"kind": kind}, source="notifications"
        )
    except Exception:
        logger.warning("notification realtime event failed (kind=%s)", kind, exc_info=True)
    # Each step runs in its own `tenant_session`. The tenant binding is
    # transaction-local (`set_config(..., true)`), and the push step commits
    # when it prunes a dead subscription: a step sharing that session after
    # the commit would run unbound, RLS would hide every row, and it would
    # silently send nothing. Separate sessions also keep one step's failure
    # (an aborted transaction) out of the next.
    push_to: list[uuid.UUID] = []
    message_to: list[uuid.UUID] = []
    try:
        async with tenant_session(tenant_id) as db:
            settings = {
                s.member_id: s
                for s in (
                    await db.execute(
                        select(m.MemberNotificationSetting).where(
                            m.MemberNotificationSetting.member_id.in_(members),
                            m.MemberNotificationSetting.kind == kind,
                        )
                    )
                ).scalars()
            }
        # An absent setting row means both channels are on.
        push_to = [mid for mid in members if mid not in settings or settings[mid].push_enabled]
        message_to = [
            mid for mid in members if mid not in settings or settings[mid].messenger_enabled
        ]
        if not messenger:
            message_to = []
    except Exception:
        logger.warning("could not read notification settings (kind=%s)", kind, exc_info=True)
    if push_to:
        try:
            async with tenant_session(tenant_id) as db:
                await send_push_to_members(
                    db,
                    tenant_id=tenant_id,
                    member_ids=push_to,
                    payload=_push_payload(
                        title_de,
                        body_de if push_body is None else push_body,
                        link,
                        classification,
                        neutral_text,
                        neutral_link=neutral_link,
                        quiet=quiet_push,
                    ),
                )
        except Exception:
            logger.warning("notification push failed (kind=%s)", kind, exc_info=True)
    if message_to:
        try:
            async with tenant_session(tenant_id) as db:
                await _send_messenger(
                    db,
                    tenant_id=tenant_id,
                    member_ids=message_to,
                    text=messenger_text or f"{title_de}\n{body_de}",
                    classification=classification,
                    neutral_text=neutral_text,
                )
        except Exception:
            logger.warning("notification messenger failed (kind=%s)", kind, exc_info=True)


def _push_payload(
    title: str,
    body: str,
    link: str,
    classification: str,
    neutral_text: str | None,
    *,
    neutral_link: str | None = None,
    quiet: bool = False,
) -> dict[str, str]:
    from oc8.channels.notice import outranks

    if quiet or outranks(classification, PUSH_CEILING):
        neutral = (neutral_text or _NEUTRAL_PUSH).split("\n", 1)[0]
        return {"title": neutral, "body": "", "url": neutral_link or link}
    return {"title": title, "body": body, "url": link}


async def _send_messenger(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    member_ids: Sequence[uuid.UUID],
    text: str,
    classification: str,
    neutral_text: str | None = None,
) -> None:
    if not member_ids:
        return
    # Imported here: the channel registry pulls in a
    # large part of the app, which itself reaches the notification service.
    from oc8.channels import registry
    from oc8.channels.binding import chosen_links
    from oc8.channels.dispatch import may_write_first, reaches, tell_sender_gated

    try:
        channels = await registry.channels_for_tenant(db, tenant_id=tenant_id)
    except Exception:
        logger.warning("could not load messenger channels for a notification", exc_info=True)
        return
    # One messenger each: a notice that cannot be delivered there is in oc8.
    links = await chosen_links(
        db, tenant_id=tenant_id, member_ids=member_ids, reaches=reaches(channels)
    )
    for link in links.values():
        try:
            if not may_write_first(channels[link.channel], link):
                logger.info(
                    "a notice stays in oc8: its %s recipient has not written for a day",
                    link.channel,
                )
                continue
            await tell_sender_gated(
                channels[link.channel],
                link.external_id or "",
                text,
                classification,
                withheld_text=neutral_text,
            )
        except Exception:
            logger.warning("notification messenger send failed (%s)", link.channel, exc_info=True)
