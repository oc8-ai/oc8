"""Making a repeated side-effectful tool call safe (§8.7 R5).

A prerequisite for a self-driving agent runtime rather than a refinement. Without
checkpoints, a killed container restarts its task from the beginning; for an agent
that writes to an external system, "from the beginning" means doing the write
again. Three identical Odoo quotes came out of exactly that kind of repetition.

Two deliberate limits:

- **Reads are not recorded.** Deduplicating a search would hide changes the agent
  is supposed to see -- the whole point of reading twice is that the answer may
  differ. This holds only as far as the CONNECTION says which of its tools are
  reads: `required_right` fail-closes an unlisted tool to `write`, so a
  connection with no declared scopes has every read cached and replayed here,
  which is the opposite of this rule. That is not hypothetical -- see
  `warn_unclassified_connection`, which exists because it happened.
- **A replay is announced, not disguised.** The stored result comes back with a
  note saying no second action was taken. Returning it silently would let the
  agent report having created a second quote that does not exist, which is a
  worse failure than the duplicate it prevents.

- **A result belongs to the login it was made with.** A call on another login,
  automatic work included, is told only that it was already done
  (`ALREADY_DONE`): what that login saw is not theirs to read.
- **A result belongs to the tool it was made with**: the same call on another
  system is another call. A connection retired since counts as the one that
  replaced it, and another department's row of the same tool as the same
  (`data_rights.systems.same_tool`): a task moves between them. A row that names
  no connection (from before it was kept) or one that is gone (perhaps connected
  anew since) stands for every connection of its task: a refused write can be
  asked for again, a second one cannot be taken back. Unless it is the very
  connection, the agent is told that the system is not known (`SYSTEM_UNKNOWN`).

- **A yes to a card is carried out once, however often the same was done before.** A task can
  be a whole conversation: Monday, then Tuesday, then Monday again. A call that runs on a
  person's approval is kept under that approval and answered only from what it did itself
  (`approval`): a retry finds that, a repeat somebody approved anew finds nothing and runs.
  A yes an "always allow" rule gave is nobody looking: a model that repeats itself within one
  run finds what that run did, whoever approved it. In a later run it is a new wish.

The trade-off this accepts: two *intentionally* identical writes inside one task that nobody
approved collapse into one. That is usually a bug, and the announcement makes it visible
rather than silent.
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from collections.abc import Mapping
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.approvals.repo import others_of_a_rules_run
from oc8.connections.tool_connection import replacement_of
from oc8.data_rights.decide import Reader
from oc8.data_rights.systems import same_tool
from oc8.ids import uuid_or_none

logger = logging.getLogger(__name__)

REPLAY_NOTE = (
    "[replay: an identical call was already executed for this task; "
    "the earlier result is returned and NO second action was taken]"
)

#: Instead of a result that was made with another login.
ALREADY_DONE = (
    "[already carried out in this task: an identical call ran before and NO second "
    "action was taken. It ran on another login, so its result is not shown]"
)

#: Added when nobody can tell which system the earlier call ran on.
SYSTEM_UNKNOWN = (
    "[which system that call ran on is not known. If this one was meant for another "
    "system, it has NOT been carried out there: say so instead of reporting it as done]"
)

#: Connections already complained about, so the warning below is one line per
#: connection per process rather than one per tool call.
_UNCLASSIFIED: set[uuid.UUID] = set()


def warn_unclassified_connection(connection_id: uuid.UUID, name: str) -> None:
    """Say out loud that a connection declares no read/write classification.

    `required_right` fail-closes an unlisted tool to `write`, which is right for
    AUTHORIZATION -- an unknown tool should need the higher right. For
    IDEMPOTENCY it inverts this module's own rule: every read then gets recorded
    AND replayed, so a second identical search inside one task is answered from
    the first one's result, with a note claiming no second action was taken. The
    agent is told the world has not changed. That is the failure this module
    exists to avoid, arriving through the door marked "safe default".

    Seen live 2026-07-30: a connection created before its plugin declared its
    scopes kept `[]` afterwards -- plugin manifests do not reach rows that
    already exist -- and its reads were still being cached three days later.
    Nothing anywhere said so, which is the only reason it lasted that long.

    Not raised and not blocked: the deployment is working, and the fix (re-apply
    the plugin so the connection gets its declared scopes) belongs to an
    operator, not to a tool call in flight.
    """
    if connection_id in _UNCLASSIFIED:
        return
    _UNCLASSIFIED.add(connection_id)
    logger.warning(
        "connection %s (%s) declares no read/write scopes: every tool on it "
        "counts as a write, so its READS are cached and replayed within a task "
        "-- a repeated search will return the first result and report that "
        "nothing was done. Re-apply the plugin that owns this connection.",
        name,
        connection_id,
    )


def args_fingerprint(arguments: Mapping[str, Any]) -> str:
    """Order-insensitive hash of a call's arguments.

    A harness may serialise the same arguments differently between attempts, so
    key order must not make it look like a different call.
    """
    canonical = json.dumps(arguments, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


def _own_fingerprint(arguments: Mapping[str, Any], connection_id: uuid.UUID) -> str:
    """What a call is kept under when the same one on another connection holds
    `args_fingerprint` already."""
    return f"{args_fingerprint(arguments)}:{connection_id}"


def _approved_fingerprint(
    arguments: Mapping[str, Any], connection_id: uuid.UUID | None, approval: str
) -> str:
    """What the call that ran on this approval is kept under. The approval as a hash: its key
    may hold the arguments (`approval_resume.Decisions`)."""
    of = hashlib.sha256(approval.encode()).hexdigest()
    return f"{args_fingerprint(arguments)}:{connection_id or ''}:{of}"


def is_kept_under(kept: str, arguments: Mapping[str, Any], connection_id: uuid.UUID) -> bool:
    """Whether `kept` is a `ToolInvocation.args_hash` a call on the connection may have."""
    own = _own_fingerprint(arguments, connection_id)
    return kept in (args_fingerprint(arguments), own) or kept.startswith(f"{own}:")


async def replayed_result(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    task_id: uuid.UUID,
    tool: str,
    arguments: Mapping[str, Any],
    reader: Reader,
    connection_id: uuid.UUID | None = None,
    approval: str | None = None,
) -> str | None:
    """The earlier result for this exact call on this connection, or None if it
    has not run yet; `ALREADY_DONE` when `reader` may not see it. `approval`: the
    person's yes it runs on (`Decisions`); then only what ran on that one counts, and for
    one a rule gave also what the same run did on its other approvals."""
    found: tuple[m.ToolInvocation, bool] | None
    if approval is not None:
        counted = [approval]
        if (card := uuid_or_none(approval)) is not None:
            others = await others_of_a_rules_run(db, tenant_id=tenant_id, approval_id=card)
            counted += map(str, others)
        kept = [_approved_fingerprint(arguments, connection_id, one) for one in counted]
        row = await db.scalar(
            select(m.ToolInvocation)
            .where(
                m.ToolInvocation.tenant_id == tenant_id,
                m.ToolInvocation.task_id == task_id,
                m.ToolInvocation.tool == tool,
                m.ToolInvocation.args_hash.in_(kept),
            )
            .order_by(m.ToolInvocation.created_at.desc(), m.ToolInvocation.id)
            .limit(1)
        )
        found = (row, True) if row is not None else None
    else:
        found = await _earlier(
            db,
            tenant_id=tenant_id,
            task_id=task_id,
            tool=tool,
            arguments=arguments,
            connection_id=connection_id,
        )
    if found is None:
        return None
    row, here = found
    told = f"{row.result}\n\n{REPLAY_NOTE}" if reader.may_read(row.account_id) else ALREADY_DONE
    return told if here else f"{told}\n{SYSTEM_UNKNOWN}"


async def earlier_invocation(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    task_id: uuid.UUID,
    tool: str,
    arguments: Mapping[str, Any],
    connection_id: uuid.UUID | None = None,
) -> m.ToolInvocation | None:
    """What is stored for this exact call on this connection, whoever asks; a
    row whose connection is not known or gone counts for each. Without a
    connection: what is stored for the call on any."""
    found = await _earlier(
        db,
        tenant_id=tenant_id,
        task_id=task_id,
        tool=tool,
        arguments=arguments,
        connection_id=connection_id,
    )
    return found[0] if found is not None else None


async def _earlier(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    task_id: uuid.UUID,
    tool: str,
    arguments: Mapping[str, Any],
    connection_id: uuid.UUID | None,
) -> tuple[m.ToolInvocation, bool] | None:
    """`earlier_invocation`, and whether it ran on this very connection, or one
    this replaced."""
    row = m.ToolInvocation
    plain = args_fingerprint(arguments)
    stored = list(
        await db.scalars(
            select(row)
            .where(
                row.tenant_id == tenant_id,
                row.task_id == task_id,
                row.tool == tool,
                # Whichever connection or approval it is kept under.
                or_(row.args_hash == plain, row.args_hash.startswith(f"{plain}:")),
            )
            # What it did last.
            .order_by(row.created_at.desc(), row.id)
        )
    )
    for one in stored:
        if one.connection_id == connection_id:
            return one, True
    if connection_id is None:
        return (stored[0], False) if stored else None
    asked = await replacement_of(db, connection_id) if stored else None
    elsewhere: m.ToolInvocation | None = None
    for one in stored:
        ran = await replacement_of(db, one.connection_id) if one.connection_id else None
        if ran is not None and asked is not None and ran.id == asked.id:
            return one, True
        if ran is None or (asked is not None and same_tool(ran, asked)):
            elsewhere = elsewhere or one
    return (elsewhere, False) if elsewhere is not None else None


async def record_invocation(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    task_id: uuid.UUID,
    tool: str,
    arguments: Mapping[str, Any],
    result: str,
    account: uuid.UUID | None = None,
    connection_id: uuid.UUID | None = None,
    approval: str | None = None,
) -> None:
    """Remember that this call ran, so a repeat can be answered from it.
    `account`: the login it ran on (`data_rights.decide.login_key`); without
    one, only automatic work gets the result back. `connection_id`: the system
    it ran on. `approval`: the person's yes it used up, if any.

    The first connection a call runs on takes its plain fingerprint, a further
    one a fingerprint of its own. So the unique key keeps its four columns: a
    process of the version before, still at work during an update or after going
    back, names exactly those when it records a write, and still finds that the
    call ran.

    A losing race is swallowed: two containers can attempt the same call after a
    restart, and the second writer must not fail the run with a unique violation.
    The first result stands, because that is the one that actually happened.
    """
    # ON CONFLICT DO NOTHING rather than catching IntegrityError: a failed flush
    # marks the whole session as needing rollback, so the caller's next statement
    # dies with PendingRollbackError -- turning a harmless race into a failed run,
    # the exact opposite of the point. Letting the database decide keeps
    # "first writer wins" without any exception crossing the session at all.
    call = {"tenant_id": tenant_id, "task_id": task_id, "tool": tool}
    kept = {**call, "result": result, "account_id": account, "connection_id": connection_id}
    if approval is not None:
        used = _approved_fingerprint(arguments, connection_id, approval)
        await _insert(db, args_hash=used, **kept)
        return
    if await _insert(db, args_hash=args_fingerprint(arguments), **kept) or connection_id is None:
        return
    ran = await earlier_invocation(
        db,
        tenant_id=tenant_id,
        task_id=task_id,
        tool=tool,
        arguments=arguments,
        connection_id=connection_id,
    )
    if ran is None or ran.connection_id != connection_id:
        await _insert(db, args_hash=_own_fingerprint(arguments, connection_id), **kept)


async def _insert(db: AsyncSession, **values: Any) -> bool:
    """Whether THIS request wrote the row."""
    won = await db.scalar(
        pg_insert(m.ToolInvocation)
        .values(id=uuid.uuid4(), **values)
        .on_conflict_do_nothing(index_elements=["tenant_id", "task_id", "tool", "args_hash"])
        .returning(m.ToolInvocation.id)
    )
    return won is not None


async def claim_invocation(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    task_id: uuid.UUID,
    tool: str,
    arguments: Mapping[str, Any],
    result: str,
) -> bool:
    """`record_invocation` that says whether THIS request wrote the row:
    `INSERT ... ON CONFLICT DO NOTHING RETURNING`. A concurrent insert of the
    same key blocks on the unique index until the first transaction ends,
    then returns nothing -- so exactly one claimant wins."""
    return await _insert(
        db,
        tenant_id=tenant_id,
        task_id=task_id,
        tool=tool,
        args_hash=args_fingerprint(arguments),
        result=result,
    )
