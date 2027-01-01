"""Member notifications: one inbox row per member, delivered after commit.

`notify` writes the rows inside the caller's transaction and only STAGES the
delivery (push, messenger, realtime) on the session. An `after_commit`
listener on the sync `Session` class -- registered once, at import, the same
way `oc8.audit.chain` registers its `before_commit` listener -- starts the
staged deliveries as background tasks once the root transaction has
committed. A rollback discards them, and so does rolling back a SAVEPOINT
they were staged inside: a decision that fails after `notify()` must not have
told anybody anything.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Final, Literal

from sqlalchemy import event, func, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, SessionTransaction

from oc8 import models as m
from oc8.db.savepoints import rolled_back_by, staged_inside
from oc8.notifications import delivery

logger = logging.getLogger(__name__)

NotificationKind = Literal[
    "board.available",
    "run.failed",
    "approval.decided",
    "agent.message",
    "batch.finished",
    "flow.finished",
    "approval.created",
    "clarification.created",
    "agent_learned",
    "agent_lesson_proposed",
    "agent_rule_suggested",
    "trigger.paused",
    "data_rights.review",
    "world.source_stopped",
    "world.own_stopped",
    "directory.changed_over",
    "world.watch",
    "messenger.link_ended",
]
#: What an agent tells its person itself (`oc8.agent.notify_owner`).
AGENT_MESSAGE: NotificationKind = "agent.message"
#: `(en, de)`.
Localized = tuple[str, str]

_PENDING_KEY = "oc8_pending_notifications"

#: Live references to running deliveries: a bare `asyncio.create_task()` result
#: that nothing holds can be garbage-collected mid-flight. Self-pruning via the
#: done callback; tests await this set to wait for deliveries deterministically.
_background_tasks: set[asyncio.Task[None]] = set()
#: How long the app waits for them when it stops.
SHUTDOWN_DELIVERY_TIMEOUT_S: Final = 5.0
#: How often one that is late is told to stop, a second apart: it has three steps.
_STOP_ROUNDS: Final = 3


@dataclass(eq=False)
class _Staged:
    tenant_id: uuid.UUID
    member_ids: list[uuid.UUID]
    kind: str
    title: Localized
    body: Localized
    link: str
    classification: str
    messenger_text: str | None
    neutral_text: str | None
    neutral_link: str | None
    push_body: str | None
    messenger: bool
    quiet_push: bool
    # The innermost SAVEPOINT open when staged (None: the root transaction).
    scope: SessionTransaction | None


async def notify(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    member_ids: Iterable[uuid.UUID],
    kind: NotificationKind,
    subject_id: uuid.UUID | None,
    title: Localized,
    body: Localized,
    link: str,
    classification: str = "internal",
    messenger_text: str | None = None,
    neutral_text: str | None = None,
    neutral_link: str | None = None,
    push_body: str | None = None,
    messenger: bool = True,
    quiet_push: bool = False,
    run_id: uuid.UUID | None = None,
) -> None:
    """Write one unread notification per member and stage its delivery.

    `messenger_text` is what a messenger cleared for `classification` is
    sent, in place of the German title and body. `neutral_text` is what a
    messenger cleared below it is sent, and push's title when the
    classification is above what push may carry (`delivery.PUSH_CEILING`):
    words that say nothing of the content. Without it, a generic notice.
    `neutral_link` is the link push gets with them, for a `link` that somebody
    else than oc8 worded; without it, `link`.
    `push_body` is push's body in place of the German body, when cleared.
    `messenger=False` for a kind another path already puts on messengers.
    `quiet_push`: push gets the neutral text whatever the classification, for
    what quotes data somebody's right decides on: it shows on a locked phone
    and passes through the browser vendor's service.
    `run_id`: the run whose own words these are, where the subject does not name it.

    A member who still has an unread notification of this `kind` about this
    `subject_id` gets that row refreshed (newer `created_at`, new text) rather
    than a second one -- repeated failures of one agent collapse into one
    entry, and the partial unique index makes that hold under concurrency.
    """
    members = list(dict.fromkeys(member_ids))
    if not members:
        return
    title_json = {"en": title[0], "de": title[1]}
    body_json = {"en": body[0], "de": body[1]}
    stmt = insert(m.MemberNotification).values(
        [
            {
                "tenant_id": tenant_id,
                "member_id": member_id,
                "kind": kind,
                "subject_id": subject_id,
                "title": title_json,
                "body": body_json,
                "link": link,
                "run_id": run_id,
            }
            for member_id in members
        ]
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=["member_id", "kind", "subject_id"],
        index_where=text("read_at IS NULL"),
        set_={
            "created_at": func.now(),
            "title": stmt.excluded.title,
            "body": stmt.excluded.body,
            "link": stmt.excluded.link,
            "run_id": stmt.excluded.run_id,
        },
    )
    await db.execute(stmt)
    sync = db.sync_session
    pending: list[_Staged] = sync.info.setdefault(_PENDING_KEY, [])
    pending.append(
        _Staged(
            tenant_id=tenant_id,
            member_ids=members,
            kind=kind,
            title=title,
            body=body,
            link=link,
            classification=classification,
            messenger_text=messenger_text,
            neutral_text=neutral_text,
            neutral_link=neutral_link,
            push_body=push_body,
            messenger=messenger,
            quiet_push=quiet_push,
            scope=sync.get_nested_transaction(),
        )
    )


def _start(item: _Staged) -> None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        logger.warning("no event loop to deliver a %s notification on", item.kind)
        return
    task = loop.create_task(
        delivery.deliver(
            tenant_id=item.tenant_id,
            member_ids=item.member_ids,
            kind=item.kind,
            title=item.title,
            body=item.body,
            link=item.link,
            classification=item.classification,
            messenger_text=item.messenger_text,
            neutral_text=item.neutral_text,
            neutral_link=item.neutral_link,
            push_body=item.push_body,
            messenger=item.messenger,
            quiet_push=item.quiet_push,
        )
    )
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


async def wait_for_deliveries(*, within_s: float) -> None:
    """Before the connections are closed: a delivery still running would open new ones, on a
    loop that ends. After `within_s` it is stopped; whom it had not reached by then has the
    notice in oc8 only."""
    if not _background_tasks:
        return
    _, late = await asyncio.wait(set(_background_tasks), timeout=within_s)
    if not late:
        return
    logger.warning("%d notification deliveries were stopped at the end", len(late))
    # Again for one that takes it for the failure of a step and goes on with the next.
    for _ in range(_STOP_ROUNDS):
        for task in late:
            task.cancel()
        _, late = await asyncio.wait(late, timeout=1)
        if not late:
            return
    logger.warning("%d notification deliveries could not be stopped", len(late))


@event.listens_for(Session, "after_commit")
def _deliver_after_commit(session: Session) -> None:
    # after_commit also fires when a SAVEPOINT is released. That is not the
    # commit: the deliveries stay staged until the root transaction commits.
    if session.in_nested_transaction():
        return
    pending: list[_Staged] | None = session.info.pop(_PENDING_KEY, None)
    for item in pending or ():
        _start(item)


@event.listens_for(Session, "after_soft_rollback")
def _drop_rolled_back(session: Session, previous_transaction: SessionTransaction) -> None:
    pending: list[_Staged] | None = session.info.get(_PENDING_KEY)
    if not pending:
        return
    rolled_back = rolled_back_by(previous_transaction)
    pending[:] = [p for p in pending if not staged_inside(p.scope, rolled_back)]


@event.listens_for(Session, "after_transaction_end")
def _clear_on_end(session: Session, transaction: SessionTransaction) -> None:
    # The root transaction is over (committed, rolled back, or closed): nothing
    # staged in it may be delivered any more.
    if transaction.parent is None:
        session.info.pop(_PENDING_KEY, None)


#: A read notification is kept this long, then pruned. Unread ones are never.
READ_RETENTION = dt.timedelta(days=90)


async def prune_read_notifications() -> int:
    """Delete notifications read more than `READ_RETENTION` ago, in every
    tenant. One tick of the worker's housekeeping timer; never raises."""
    from sqlalchemy import delete

    from oc8.db.session import tenant_session
    from oc8.triggers.scheduler import list_active_tenant_ids

    try:
        tenants = await list_active_tenant_ids()
    except Exception:
        logger.warning("notifications: could not list tenants; skipping prune", exc_info=True)
        return 0
    deleted = 0
    cutoff = dt.datetime.now(dt.UTC) - READ_RETENTION
    for tenant_id in tenants:
        try:
            async with tenant_session(tenant_id) as db:
                result = await db.execute(
                    delete(m.MemberNotification).where(
                        m.MemberNotification.tenant_id == tenant_id,
                        m.MemberNotification.read_at.is_not(None),
                        m.MemberNotification.read_at < cutoff,
                    )
                )
            deleted += getattr(result, "rowcount", 0) or 0
        except Exception:
            logger.warning("notifications: prune failed for tenant %s", tenant_id, exc_info=True)
    return deleted
