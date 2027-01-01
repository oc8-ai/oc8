"""Who is told what when a board is created, a run fails, an approval is decided.

Each hook runs inside its business funnel's own transaction (`notify` writes
the rows there and delivers only after commit), and inside a SAVEPOINT of its
own: a notification that cannot be addressed or written is logged and dropped,
never the reason a board apply, a run's ending or a decision fails.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
import uuid
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, Final, Literal
from urllib.parse import quote

from sqlalchemy import ColumnElement, and_, desc, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.authz.authority import assigned_role_holds
from oc8.authz.permissions import (
    APPROVAL_DECIDE_ANY,
    BUILTIN_ROLE_PERMISSIONS,
    DEPARTMENT,
    MANAGE,
    MEMBER,
    WORLD,
    perm,
    permissions_for,
)
from oc8.connections.acting import resolve_acting_person
from oc8.notifications.service import Localized, notify
from oc8.runtime.ended import (
    ENDED_REASON_KEY,
    NO_PROGRESS_OUTPUT,
    STEP_LIMIT,
    STEP_LIMIT_OUTPUT,
    TOKEN_LIMIT_OUTPUT,
)

if TYPE_CHECKING:
    from oc8.data_rights.reach import Ending, Loss

logger = logging.getLogger(__name__)


FailureCategory = Literal["connection_required", "step_limit", "model_error", "error"]

#: The only text a failure notification carries about WHY. Never the run's own
#: error, which may quote a customer's data or a provider's response body.
CATEGORY_TEXT: dict[FailureCategory, Localized] = {
    "connection_required": (
        "A connection has to be set up first.",
        "Zuerst muss eine Verbindung eingerichtet werden.",
    ),
    "step_limit": (
        "It reached its step or token limit, or kept repeating the same call.",
        "Das Schritt- oder Tokenlimit wurde erreicht, oder derselbe Aufruf wiederholte sich.",
    ),
    "model_error": (
        "The language model could not answer.",
        "Das Sprachmodell konnte nicht antworten.",
    ),
    "error": (
        "The run ended with an error.",
        "Der Lauf endete mit einem Fehler.",
    ),
}

# How each place that fails a run leaves its reason on `run.context` (see
# `runtime/executor.py` and the closers beside it), and the category it gets:
#
#   executor ~846   agent row gone        error "agent not found"            -> error
#   executor ~894   hire gate             error "agent awaiting hire …"      -> error
#   executor ~1025  _resolve_mcp_conn.    error "tool '…' needs a login …",
#                                         "… pinned login …", "tool '…' is
#                                         pinned to …", "unknown MCP
#                                         connection: …"                     -> connection_required
#   runtime_env     (any site)            connection_required {…}            -> connection_required
#   executor ~1272  the runtime raised    error repr(exc):
#                                           "TimeoutError(" (the docker
#                                           driver's wait past the step
#                                           budget)                          -> step_limit
#                                           "ProviderBudgetExceeded(",
#                                           "HTTPStatusError(", "AutoRouter
#                                           Error(", "TenantKeyRequired(" …  -> model_error
#                                           any other exception              -> error
#   executor ~1431  repeated question     error str(exc)                     -> error
#   executor ~1464  unknown status        error "unknown run status: …"      -> error
#   executor ~1464  runtime said failed   output only, no error:
#                                           auto-router, answer budget,
#                                           quota, rate-limit sentences      -> model_error
#                                           "Reached step limit."            -> step_limit
#                                           anything else                    -> error
#   executor ~1712  lease lost            error "lease lost: …"              -> error
#   reconcile       heartbeat lapsed      error REASON                       -> error
#
# `run.phase` only ever holds the workspace start phases (provisioning,
# starting); a run failing in one of them failed to START, which says nothing
# about a step budget or a model, so phase maps to `error` like the rest.
_CONNECTION_ERROR = re.compile(
    r"^(connection_required\b|unknown MCP connection:"
    r"|tool .+? (needs a login|has an unreadable pinned login|is pinned to ))"
)
_STEP_LIMIT_ERRORS = ("TimeoutError(",)
_MODEL_ERRORS = (
    "ProviderBudgetExceeded(",
    "HTTPStatusError(",
    "AutoRouterError(",
    "TenantKeyRequired(",
    "SubscriptionModelNotManualOnly(",
    "EmbeddingUnavailable(",
)
_STEP_LIMIT_OUTPUTS = (STEP_LIMIT_OUTPUT, TOKEN_LIMIT_OUTPUT, NO_PROGRESS_OUTPUT)
_MODEL_OUTPUTS = (
    "Auto model router misconfigured:",
    "The model used its whole answer budget",
    "The model declined this request",
    "The monthly token quota for",
    "The model provider is rate-limiting",
)


def failure_category(run: m.AgentRun) -> FailureCategory:
    """A fixed reason for a failed run. Reads the raw error; returns none of it."""
    ctx = run.context or {}
    if ctx.get("connection_required"):
        return "connection_required"
    error = ctx.get("error")
    if isinstance(error, str) and error:
        if _CONNECTION_ERROR.match(error):
            return "connection_required"
        if error.startswith(_STEP_LIMIT_ERRORS):
            return "step_limit"
        if error.startswith(_MODEL_ERRORS):
            return "model_error"
        return "error"
    if ctx.get(ENDED_REASON_KEY) == STEP_LIMIT:
        # A chat turn that ran out of steps answers with its wrap-up text, so
        # the marker, not the output, says how it ended (spec §11.1).
        return "step_limit"
    output = ctx.get("output")
    if isinstance(output, str):
        # Still read for runs recorded before the marker, and for runs that
        # are not chat turns, which keep the fixed line.
        if output.startswith(_STEP_LIMIT_OUTPUTS):
            return "step_limit"
        if output.startswith(_MODEL_OUTPUTS):
            return "model_error"
    return "error"


async def _guarded(db: AsyncSession, what: str, hook: Callable[[], Awaitable[object]]) -> bool:
    """Run `hook` in a SAVEPOINT; on failure roll back only that, log it and
    return False.
    Rolling back the savepoint also drops whatever `notify` staged in it.

    The caller's pending rows are flushed FIRST and outside the guard:
    `begin_nested()` would flush them itself, and a business write that fails
    there (the run's transition row, the board's audit row) must raise from
    the caller -- not be logged as a notice and leave a dead transaction."""
    await db.flush()
    try:
        async with db.begin_nested():
            await hook()
    except Exception:
        logger.warning("notifications: could not notify about %s", what, exc_info=True)
        return False
    return True


async def seat_holders(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    department_id: uuid.UUID,
    agent_manage: bool = False,
) -> list[uuid.UUID]:
    """Live members holding a live seat in this live department -- and with
    `agent_manage` on it, when asked. `all_departments` alone is not a seat."""
    seat = m.OrgMemberDepartment
    stmt = (
        select(m.OrgMember.id)
        .join(seat, seat.member_id == m.OrgMember.id)
        .join(m.Department, m.Department.id == seat.department_id)
        .where(
            m.OrgMember.tenant_id == tenant_id,
            m.OrgMember.deleted_at.is_(None),
            seat.tenant_id == tenant_id,
            seat.department_id == department_id,
            seat.revoked_at.is_(None),
            m.Department.deleted_at.is_(None),
        )
        .order_by(m.OrgMember.id)
    )
    if agent_manage:
        stmt = stmt.where(seat.agent_manage.is_(True))
    return list(dict.fromkeys((await db.execute(stmt)).scalars()))


async def on_board_created(
    db: AsyncSession, *, board: m.DataBoard, actor_member_id: uuid.UUID | None
) -> None:
    """Tell the board's department's seat holders, not whoever created it."""

    async def _hook() -> None:
        agent = await db.get(m.Agent, board.agent_id) if board.agent_id else None
        title: Localized = ("New dashboard", "Neues Dashboard")
        body = f"{board.title} · {agent.name}" if agent is not None else board.title
        members = await seat_holders(
            db, tenant_id=board.tenant_id, department_id=board.department_id
        )
        await notify(
            db,
            tenant_id=board.tenant_id,
            member_ids=[mid for mid in members if mid != actor_member_id],
            kind="board.available",
            subject_id=board.id,
            # Same kind and body shape as a share (`boards/sharing.py`):
            # "<board> · <agent>". The title carries the reason -- "New
            # dashboard" here, "Dashboard shared with you" there.
            title=title,
            body=(body, body),
            link="/workspace",
            classification="internal",
            # An agent chose the wording of the title, out of a chat that may have read
            # anything, and no board says which: it stays in oc8.
            messenger_text=title[1],
            neutral_text=title[1],
            quiet_push=True,
        )

    await _guarded(db, f"board {board.id}", _hook)


async def on_run_failed(db: AsyncSession, run: m.AgentRun) -> None:
    """Tell the person behind the run; with nobody behind it, the department's
    agent managers. The Copilot's own runs tell nobody."""

    async def _hook() -> None:
        agent = await db.get(m.Agent, run.agent_id)
        if agent is None or agent.is_tenant_assistant:
            return
        person = (await resolve_acting_person(db, run)).member_id
        members = (
            [person]
            if person is not None
            else await seat_holders(
                db, tenant_id=run.tenant_id, department_id=agent.department_id, agent_manage=True
            )
        )
        reason = CATEGORY_TEXT[failure_category(run)]
        await notify(
            db,
            tenant_id=run.tenant_id,
            member_ids=members,
            kind="run.failed",
            # Per agent, so repeated failures collapse into the one unread row.
            subject_id=agent.id,
            title=(
                f"Agent '{agent.name}' failed",
                f"Agent ‚{agent.name}‘ fehlgeschlagen",  # noqa: RUF001
            ),
            body=reason,
            # The failed run's technical view. A collapsed row takes the
            # latest run's link (`service.notify` updates it on conflict).
            link=f"/agents/{agent.id}?tab=livelog&runId={run.id}",
            classification="internal",
        )

    await _guarded(db, f"run {run.id}", _hook)


async def _of_a_chat_with_oscar(db: AsyncSession, run: m.AgentRun) -> list[uuid.UUID] | None:
    """The one live member a run of Oscar's belongs to, or nobody
    (`copilot.privacy`); None for any other agent's run."""
    from oc8.copilot.privacy import oscar_run_members

    conversation = await oscar_run_members(db, [run.id])
    if run.id not in conversation:
        return None
    found = await db.scalars(
        select(m.OrgMember.id).where(
            m.OrgMember.tenant_id == run.tenant_id,
            m.OrgMember.id == conversation[run.id],
            m.OrgMember.deleted_at.is_(None),
        )
    )
    return list(found.all())


def _of_a_card(text: str) -> str:
    """The words of a card as every notice may quote them: like the card on a messenger
    (`channels.content`), without credentials and with nothing hidden in them."""
    from oc8.channels.secrets_shown import safe_text
    from oc8.channels.shown import one_line

    return one_line(safe_text(text))


async def on_approval_decided(db: AsyncSession, approval: m.ApprovalRequest) -> None:
    """Tell the person behind the run that raised it, unless they decided it."""

    async def _hook() -> None:
        from oc8.approvals.content import read_data, withheld_from, yes_if_unknown
        from oc8.channels.replies import classification_of_card

        if approval.task_id is None:
            return
        run = (
            await db.execute(
                select(m.AgentRun)
                .where(m.AgentRun.task_id == approval.task_id)
                .order_by(desc(m.AgentRun.created_at), desc(m.AgentRun.id))
                .limit(1)
            )
        ).scalar_one_or_none()
        if run is None:
            return
        conversation = await _of_a_chat_with_oscar(db, run)
        if conversation is None:
            person = (await resolve_acting_person(db, run)).member_id
        else:
            person = conversation[0] if conversation else None
        if person is None or person == approval.decided_by:
            return
        decider = await db.get(m.OrgMember, approval.decided_by) if approval.decided_by else None
        name = decider.display_name if decider is not None else ""
        body: Localized = (name, name) if name else ("Someone", "Jemand")
        asked = _of_a_card(approval.title or "")
        if approval.status == "approved":
            title: Localized = (f"Approved: {asked}", f"Genehmigt: {asked}")
            # What push and an uncleared messenger get: the request's title
            # can quote whatever the agent wrote.
            neutral = "Genehmigt: eine Anfrage"
        else:
            title = (f"Rejected: {asked}", f"Abgelehnt: {asked}")
            neutral = "Abgelehnt: eine Anfrage"
        # Whose run it is need not see all it read: a schedule's, say.
        if await yes_if_unknown(
            db, approval, lambda: withheld_from(db, [approval], member_id=person)
        ):
            title = withheld_title("approval.decided", approval.status)
        session_id = (run.context or {}).get("chat_session_id")
        # A chat lives in the Copilot page (`frontend/src/routes/oscar.tsx`).
        link = f"/oscar?session={session_id}" if session_id else f"/agents/{run.agent_id}?tab=live"
        await notify(
            db,
            tenant_id=approval.tenant_id,
            member_ids=[person],
            kind="approval.decided",
            subject_id=approval.id,
            title=title,
            body=body,
            link=link,
            classification=await classification_of_card(db, approval),
            neutral_text=neutral,
            quiet_push=await yes_if_unknown(db, approval, lambda: read_data(db, approval)),
        )

    await _guarded(db, f"approval {approval.id}", _hook)


#: What push and an uncleared messenger carry about a new approval or question
#: when its text is above what they may (`delivery.PUSH_CEILING`).
_NEUTRAL_APPROVAL = "Neue Freigabe angefordert"
_NEUTRAL_QUESTION = "Neue Rückfrage an dich"
_NEUTRAL_DIRECTORY = "In „Wer ist wer“ gibt es etwas zu prüfen."
_NEUTRAL_WATCH = "Es gibt Neues bei etwas, das du beobachtest."
_NEUTRAL_WATCHES = "Es gibt noch mehr Neues bei deinen Beobachtungen."
#: The app's sentence wherever content is left out for a reader (`ContentWithheld`).
WITHHELD: Localized = (
    "This content isn't shared with you.",
    "Dieser Inhalt ist für dich nicht freigegeben.",
)
#: Its sentence for what comes from a system an administrator blocks (`useBlockedText`).
BLOCKED: Localized = (
    "Hidden: this comes from a system your administrators have blocked for personal logins at "
    "the moment. It comes back when the block ends.",
    "Ausgeblendet: Das stammt aus einem System, das die Administration gerade für persönliche "
    "Logins gesperrt hat. Es ist wieder da, wenn die Sperre endet.",
)
#: The same for a message whose run nobody can tell.
MAYBE_BLOCKED: Localized = (
    "Hidden: this may come from a system your administrators have blocked for personal logins at "
    "the moment. It comes back when the block ends.",
    "Ausgeblendet: Das stammt vielleicht aus einem System, das die Administration gerade für "
    "persönliche Logins gesperrt hat. Es ist wieder da, wenn die Sperre endet.",
)
_BODY_CHARS = 200


def withheld_title(kind: str, status: str) -> Localized:
    """The title of a notice about an approval whose words are not for whoever
    was told of it (`approvals.content`); `status` is the card's."""
    if kind == "approval.created":
        return ("New approval", "Neue Freigabe")
    if status == "approved":
        return ("Approved: a request", "Genehmigt: eine Anfrage")
    return ("Rejected: a request", "Abgelehnt: eine Anfrage")


def _short(text: str | None) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= _BODY_CHARS else text[: _BODY_CHARS - 1] + "\u2026"


async def _candidates(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    *,
    department_id: uuid.UUID | None,
    only: uuid.UUID | None = None,
) -> list[m.OrgMember]:
    """Live members who could possibly act on something filed in
    `department_id`: `only` alone when the card is one person's; otherwise
    those who decide everywhere (`all_departments`, or `approval:decide_any`
    through the assigned role -- else through the last token role seen), or
    who hold a live seat there. A
    coarse pre-filter so the full predicate runs on a few, never on a whole
    tenant: it only ever leaves people out who could not pass that predicate."""
    member = m.OrgMember
    stmt = select(member).where(member.tenant_id == tenant_id, member.deleted_at.is_(None))
    if only is not None:
        stmt = stmt.where(member.id == only)
    else:
        seat = m.OrgMemberDepartment
        # Deciding everywhere comes from `all_departments`, or from
        # `approval:decide_any` -- resolved as `scope_for_member` does: an
        # assigned role replaces the token's role, which counts only for a
        # member with no assigned role.
        token_roles = [
            r for r in BUILTIN_ROLE_PERMISSIONS if APPROVAL_DECIDE_ANY in permissions_for(r)
        ]
        reach: list[ColumnElement[bool]] = [
            member.all_departments.is_(True),
            assigned_role_holds(APPROVAL_DECIDE_ANY),
            and_(member.role_id.is_(None), member.last_token_role.in_(token_roles)),
        ]
        if department_id is not None:
            reach.append(
                select(seat.id)
                .where(
                    seat.member_id == member.id,
                    seat.department_id == department_id,
                    seat.revoked_at.is_(None),
                )
                .exists()
            )
        stmt = stmt.where(or_(*reach))
    return list((await db.execute(stmt.order_by(member.id))).scalars())


async def approval_deciders(db: AsyncSession, approval: m.ApprovalRequest) -> list[uuid.UUID]:
    """The live members who may decide `approval`: the very rule
    `decide_approval` applies (`approvals.service.decision_refusal`), asked of
    each member standing where their stored row and last token put them.
    Nobody whose standing cannot be resolved is included."""
    from oc8.approvals.service import may_decide_approval
    from oc8.auth.principal import Principal
    from oc8.authz.scope import HumanActor, scope_for_member

    found: list[uuid.UUID] = []
    from oc8.approvals.repo import direct_access_owner, is_member_owned

    only = direct_access_owner(approval) if is_member_owned(approval) else None
    if is_member_owned(approval) and only is None:
        return []  # nobody decides it: nobody is told
    for member in await _candidates(
        db, approval.tenant_id, department_id=approval.department_id, only=only
    ):
        role = member.last_token_role
        scope = await scope_for_member(db, member, token_role=role)
        actor = HumanActor(
            principal=Principal(
                subject=member.subject, tenant_id=approval.tenant_id, role=role or ""
            ),
            member=member,
            scope=scope,
            via="notification",
        )
        if await may_decide_approval(db, approval, actor=actor):
            found.append(member.id)
    return found


async def on_approval_created(db: AsyncSession, approval: m.ApprovalRequest) -> None:
    """Tell the members who may decide a new approval -- nobody else. Their
    `approval.created` settings decide push and messenger; the bell row is
    always written. This is the only push a new approval produces, and it says
    what for only when the work that asks read no data."""

    async def _hook() -> None:
        from oc8.approvals.content import read_data, yes_if_unknown
        from oc8.channels.replies import classification_of_card

        if approval.status != "pending":
            return
        members = await approval_deciders(db, approval)
        title = _of_a_card(approval.title or "") or "Approval requested"
        # Cut last: what is cut off a credential would no longer be known for one.
        body = _short(_of_a_card(approval.detail or ""))
        await notify(
            db,
            tenant_id=approval.tenant_id,
            member_ids=members,
            kind="approval.created",
            subject_id=approval.id,
            title=(f"New approval: {title}", f"Neue Freigabe: {title}"),
            body=(body, body),
            link=f"/approvals?approval={quote(str(approval.id), safe='')}",
            classification=await classification_of_card(db, approval),
            neutral_text=_NEUTRAL_APPROVAL,
            quiet_push=await yes_if_unknown(db, approval, lambda: read_data(db, approval)),
            # `channels.dispatch.announce` already tells each decider's
            # messenger, with buttons, and reads this kind's messenger setting.
            messenger=False,
        )

    await _guarded(db, f"approval {approval.id}", _hook)


async def clarification_addressees(
    db: AsyncSession, run: m.AgentRun, agent_id: uuid.UUID
) -> list[uuid.UUID]:
    """Who a question an agent asked is addressed to: the person the run acts
    for, else everybody who may answer for the agent's department -- and in
    both cases only those the answer rule admits (`workspace.queue.
    may_answer_clarification`, the one `answer_clarification` applies). A
    question of Oscar's is asked of the member he is talking to, and of nobody
    else (`copilot.privacy`), one that rests on a member's own mails of them."""
    from oc8.authz.scope import scope_for_member
    from oc8.data_rights.results import for_one_alone
    from oc8.workspace.queue import may_answer_clarification

    conversation = await _of_a_chat_with_oscar(db, run)
    if conversation is not None:
        return conversation
    alone = await for_one_alone(db, [run.id])
    if run.id in alone:
        only = await db.get(m.OrgMember, alone[run.id]) if alone[run.id] else None
        return [only.id] if only is not None and only.deleted_at is None else []
    person = (await resolve_acting_person(db, run)).member_id
    department_id = await db.scalar(select(m.Agent.department_id).where(m.Agent.id == agent_id))
    answerers: list[uuid.UUID] = []
    for member in await _candidates(db, run.tenant_id, department_id=department_id):
        scope = await scope_for_member(db, member, token_role=member.last_token_role)
        if await may_answer_clarification(db, agent_id=agent_id, scope=scope):
            answerers.append(member.id)
    # The person the run acts for, when they may answer; otherwise everybody
    # who may, so a question is never left undelivered.
    return [person] if person in answerers else answerers


async def _chat_asker(db: AsyncSession, run: m.AgentRun) -> tuple[str, list[uuid.UUID]] | None:
    """For a chat turn (`source="chat"` with a `chat_session_id`, the test
    `chat.service.record_answer_turn` applies): the chat's link and the one
    member it belongs to -- nobody when that member, or the chat, is gone.
    None for any other run."""
    raw = (run.context or {}).get("chat_session_id")
    if run.source != "chat" or not raw:
        return None
    try:
        session_id = uuid.UUID(str(raw))
    except ValueError:
        return None
    # A chat lives in the Copilot page (`frontend/src/routes/oscar.tsx`).
    link = f"/oscar?session={quote(str(session_id), safe='')}"
    member_id = await db.scalar(
        select(m.ChatSession.member_id)
        .join(
            m.OrgMember,
            (m.OrgMember.id == m.ChatSession.member_id)
            & (m.OrgMember.tenant_id == m.ChatSession.tenant_id),
        )
        .where(
            m.ChatSession.id == session_id,
            m.ChatSession.tenant_id == run.tenant_id,
            m.OrgMember.deleted_at.is_(None),
        )
    )
    return link, ([member_id] if member_id is not None else [])


async def _question_withheld(
    db: AsyncSession, run: m.AgentRun, member_id: uuid.UUID, *, in_chat: bool
) -> bool:
    """Whether the one member a question goes to is told that
    `run` asks, but not what: they may neither answer it (a colleague wrote the
    turn, say) nor see what it read (R58, R94)."""
    from oc8.authz.scope import scope_for_member
    from oc8.data_rights.results import asked_of_another, hidden_among
    from oc8.runtime.person import may_answer_its_question
    from oc8.workspace.queue import answering_department

    if await asked_of_another(db, run.id, member_id):
        return True
    if not await hidden_among(db, [run.id], member_id=member_id):
        return False
    member = await db.get_one(m.OrgMember, member_id)
    if in_chat:
        return not may_answer_its_question(run.context or {}, member)
    scope = await scope_for_member(db, member, token_role=member.last_token_role)
    department = await answering_department(
        db, run_id=run.id, agent_id=run.agent_id, scope=scope, member_id=member_id
    )
    return department is None


async def on_clarification_created(
    db: AsyncSession, run: m.AgentRun, clarification: m.Clarification
) -> None:
    """Tell the people an agent's new question is addressed to. A question the
    Copilot asks inside a chat is that chat's member's alone: it is answered
    there (`chat.service.answer_parked_question`), so it is never offered to
    anyone else, links to the chat, and skips the messenger -- the chat's own
    door (the app, or the executor's reply on Telegram) already carries it."""

    async def _hook() -> None:
        from oc8.channels.replies import classification_of
        from oc8.data_rights.results import for_one_alone
        from oc8.knowledge.embedding_policy import strictest

        chat = await _chat_asker(db, run)
        if chat is not None:
            link, members = chat
        else:
            members = await clarification_addressees(db, run, clarification.agent_id)
            link = f"/approvals?question={quote(str(clarification.id), safe='')}"
        agent = await db.get(m.Agent, clarification.agent_id)
        name = agent.name if agent is not None else ""
        question = _short(clarification.question)
        body: Localized = (question, question)
        # One member's own, whether or not they may answer; anybody else
        # addressed may.
        personal = (
            chat is not None
            or await _of_a_chat_with_oscar(db, run) is not None
            or run.id in await for_one_alone(db, [run.id])
        )
        if personal and members:
            if await _question_withheld(db, run, members[0], in_chat=chat is not None):
                body = WITHHELD
        await notify(
            db,
            tenant_id=clarification.tenant_id,
            member_ids=members,
            kind="clarification.created",
            subject_id=clarification.id,
            title=(
                f"Question from '{name}'" if name else "A question for you",
                f"Rückfrage von ‚{name}‘" if name else "Rückfrage an dich",  # noqa: RUF001
            ),
            body=body,
            link=link,
            # What an agent asks can quote anything it has read; the push
            # carries neutral words only, like a restricted notice.
            classification=strictest("confidential", await classification_of(db, run)),
            neutral_text=_NEUTRAL_QUESTION,
            messenger=chat is None,
        )

    await _guarded(db, f"question {clarification.id}", _hook)


async def _mark_read(
    db: AsyncSession, tenant_id: uuid.UUID, kind: str, subject_ids: list[uuid.UUID]
) -> None:
    """Whoever was told about these is no longer waiting on them: their unread
    rows of `kind` about them are read, for every member."""
    n = m.MemberNotification
    await db.execute(
        update(n)
        .where(
            n.tenant_id == tenant_id,
            n.kind == kind,
            n.subject_id.in_(subject_ids),
            n.read_at.is_(None),
        )
        .values(read_at=func.now())
    )


async def on_approval_closed(db: AsyncSession, approval: m.ApprovalRequest) -> None:
    """Decided, expired or withdrawn: the "new approval" rows are stale."""

    async def _hook() -> None:
        await _mark_read(db, approval.tenant_id, "approval.created", [approval.id])

    await _guarded(db, f"closing approval {approval.id}", _hook)


async def on_clarifications_answered(
    db: AsyncSession, tenant_id: uuid.UUID, clarification_ids: list[uuid.UUID]
) -> None:
    if not clarification_ids:
        return

    async def _hook() -> None:
        await _mark_read(db, tenant_id, "clarification.created", clarification_ids)

    await _guarded(db, "answered questions", _hook)


#: How long before the first review ends the administrators are reminded.
_REVIEW_REMINDER: Final = dt.timedelta(days=3)


async def department_administrators(db: AsyncSession, tenant_id: uuid.UUID) -> list[uuid.UUID]:
    return await _holders(db, tenant_id, perm(DEPARTMENT, MANAGE))


async def member_managers(db: AsyncSession, tenant_id: uuid.UUID) -> list[uuid.UUID]:
    return await _holders(db, tenant_id, perm(MEMBER, MANAGE))


async def _holders(db: AsyncSession, tenant_id: uuid.UUID, permission: str) -> list[uuid.UUID]:
    """The live members who hold `permission` tenant-wide, as the gate of its
    routes decides it, by their stored row and last token."""
    from oc8.authz.authority import authority_for_member

    members = await db.scalars(
        select(m.OrgMember)
        .where(m.OrgMember.tenant_id == tenant_id, m.OrgMember.deleted_at.is_(None))
        .order_by(m.OrgMember.id)
    )
    # Of a member it hangs on their role alone, assigned or else of the token
    # (`authority_for_member`), so each is asked about once.
    holds: dict[uuid.UUID | str | None, bool] = {}
    found = []
    for member in list(members):
        role = member.role_id or member.last_token_role
        if role not in holds:
            authority = await authority_for_member(db, member, token_role=member.last_token_role)
            holds[role] = permission in authority.tenant_wide
        if holds[role]:
            found.append(member.id)
    return found


async def on_source_stopped(db: AsyncSession, source: m.WorldSource) -> None:
    """Tell those who may do something about it that the map no longer follows a
    system. Called once, with the stop (`world.sync`)."""

    async def _hook() -> None:
        name = await db.scalar(
            select(m.McpConnection.name).where(m.McpConnection.id == source.connection_id)
        )
        en, de = (
            (
                "Many records are missing there. Were they deleted?",
                "Dort fehlen viele Datensätze. Wurden sie gelöscht?",
            )
            if source.problem == "many_gone"
            else ("Its login has to be checked.", "Der Zugang muss geprüft werden.")
        )
        await notify(
            db,
            tenant_id=source.tenant_id,
            member_ids=await _holders(db, source.tenant_id, perm(WORLD, MANAGE)),
            kind="world.source_stopped",
            subject_id=source.id,
            title=("A system is no longer read", "Ein System wird nicht mehr gelesen"),
            body=(f"{name}: {en}", f"{name}: {de}"),
            link="/connections",
            classification="internal",
        )

    await _guarded(db, f"stopped source {source.id}", _hook)


async def on_own_source_stopped(
    db: AsyncSession, *, tenant_id: uuid.UUID, member_id: uuid.UUID, source_id: uuid.UUID
) -> None:
    """Tell a member, and nobody else, that their own appointments, mails or chats are
    no longer read. Called once, with the stop (`world.own.sync`). It says no more than
    that, and not why, as the login need not be to blame: it also goes to a locked phone."""

    async def _hook() -> None:
        await notify(
            db,
            tenant_id=tenant_id,
            member_ids=[member_id],
            kind="world.own_stopped",
            subject_id=source_id,
            title=(
                "One of your own accounts is no longer read",
                "Eines deiner eigenen Konten wird nicht mehr gelesen",
            ),
            body=(
                "Oscar no longer gets anything new from it. Under Connections you see what to do.",
                "Oscar bekommt daraus nichts Neues mehr. Unter Verbindungen siehst du, was zu "
                "tun ist.",
            ),
            link="/connections",
            classification="internal",
        )

    await _guarded(db, f"stopped own source {source_id}", _hook)


async def on_directory_changed_over(
    db: AsyncSession, tenant_id: uuid.UUID, managers: list[uuid.UUID]
) -> None:
    """Tell those who manage the members that "Who's who" is another list now. It says
    neither who is hidden nor how many are. Not contained: the transaction is this
    notice's own (`directory.sync`), and is repeated if it fails."""
    await notify(
        db,
        tenant_id=tenant_id,
        member_ids=managers,
        kind="directory.changed_over",
        # One unread row per person, however often it changes.
        subject_id=tenant_id,
        title=(
            "The list in “Who's who” has changed",
            "Die Liste in „Wer ist wer“ hat sich geändert",
        ),
        body=(
            "People are hidden there: please check it.",
            "Dort sind Personen ausgeblendet: Bitte prüfe sie.",
        ),
        link="/directory",
        classification="internal",
        # That people are hidden is for who manages the members: neither for a locked
        # phone nor for the service behind a messenger.
        messenger_text=_NEUTRAL_DIRECTORY,
        neutral_text=_NEUTRAL_DIRECTORY,
        quiet_push=True,
    )


async def on_link_taken_over(db: AsyncSession, link: m.ApprovalChannelBinding) -> None:
    """Tell the member whose messenger account somebody else linked: not who, as an
    account passed on is no reason to name either to the other. Not contained: the link
    does not move without it."""
    from oc8.channels.registry import label_of

    assert link.member_id is not None
    messenger = label_of(link.channel)
    await notify(
        db,
        tenant_id=link.tenant_id,
        member_ids=[link.member_id],
        kind="messenger.link_ended",
        subject_id=link.id,
        title=(
            "Your messenger is no longer linked",
            "Dein Messenger ist nicht mehr verknüpft",
        ),
        body=(
            f"The account you had linked ({messenger}) was linked by somebody else in your "
            "organisation. Nothing of yours is sent there any more. To link one again, request "
            "a new code in your profile. If you still use this account yourself, tell your "
            "administrator.",
            f"Das Konto, das du verknüpft hattest ({messenger}), hat jemand anderes in "
            "deiner Organisation verknüpft. Von dir geht nichts mehr dorthin. Um wieder eines "
            "zu verknüpfen, fordere in deinem Profil einen neuen Code an. Wenn du dieses Konto "
            "noch selbst nutzt, sag deiner Administration Bescheid.",
        ),
        link="/profile",
        classification="internal",
    )


async def on_watch_news(
    db: AsyncSession, tenant_id: uuid.UUID, member_id: uuid.UUID, watch_id: uuid.UUID | None
) -> None:
    """Tell a member that something is new at what they watch; without `watch_id` that there
    is more than they are told of in a day. No word of what it is: the page says that, to
    whoever may see it then. Not contained: it is stored with what was told, or not at all
    (`world.watch.telling`)."""
    neutral = _NEUTRAL_WATCH if watch_id is not None else _NEUTRAL_WATCHES
    await notify(
        db,
        tenant_id=tenant_id,
        member_ids=[member_id],
        kind="world.watch",
        subject_id=watch_id or member_id,
        title=(
            "Something is new at one of your watches."
            if watch_id is not None
            else "There is more news at your watches.",
            neutral,
        ),
        body=(
            "The company overview shows you what it is.",
            "Was es ist, siehst du in der Firmenübersicht.",
        ),
        link=f"/overview?watch={watch_id}" if watch_id is not None else "/overview",
        classification="internal",
        messenger_text=neutral,
        neutral_text=neutral,
        quiet_push=True,
    )


async def on_agents_wait_for_a_decision(
    db: AsyncSession, *, tenant_id: uuid.UUID, now: dt.datetime | None = None
) -> bool:
    """Tell the administrators that agents from before data rights wait for a
    decision on who may ask them, and remind them shortly before the first
    review ends: each once per organisation, and never while none waits.
    Nobody told by then is only reminded. The owner of a personal department
    is told the same way about their own agents, which nobody else learns of.
    Called daily (`data_rights.review`). Whether nothing failed on the way."""
    from oc8.agent.harness.prompts import resolve_timezone
    from oc8.data_rights.reach import data_systems
    from oc8.data_rights.releases import in_review_sql
    from oc8.data_rights.review import waiting_agents

    now = now or dt.datetime.now(dt.UTC)
    org = m.Organization

    async def _hook() -> None:
        told, reminded, zone = (
            await db.execute(
                select(
                    org.data_rights_review_told_at,
                    org.data_rights_review_reminded_at,
                    org.timezone,
                ).where(org.id == tenant_id)
            )
        ).one()
        first_end = await db.scalar(
            select(func.min(m.Agent.data_rights_review_until)).where(
                m.Agent.tenant_id == tenant_id, in_review_sql(now)
            )
        )
        if reminded or first_end is None or (told and first_end - now > _REVIEW_REMINDER):
            return  # the common day, without looking at any agent
        waiting = await waiting_agents(db, tenant_id, await data_systems(db, tenant_id), now)
        if not waiting:
            return
        until = min(end for _, end, _ in waiting)
        remind = until - now <= _REVIEW_REMINDER
        if told and not remind:
            return
        administrators = await department_administrators(db, tenant_id)
        if not administrators:
            return
        # Of several workers one gets the row. Undone with the savepoint when
        # the notice cannot be written.
        column = org.data_rights_review_reminded_at if remind else org.data_rights_review_told_at
        mine = await db.scalar(
            update(org)
            .where(org.id == tenant_id, column.is_(None))
            .values({column: now})
            .returning(org.id)
            .execution_options(synchronize_session=False)
        )
        if mine is None:
            return
        day = until.astimezone(resolve_timezone(zone)[1])
        n = len(waiting)
        en_day, de_day = f"{day.day} {day:%B %Y}", f"{day:%d.%m.%Y}"
        en_who, de_who = f"{n} agent{'s' * (n != 1)}", f"{n} Agent{'s' * (n != 1)}"
        still = " still" if remind else ""
        await notify(
            db,
            tenant_id=tenant_id,
            member_ids=administrators,
            kind="data_rights.review",
            # One unread row per person: the reminder takes the first one's place.
            subject_id=tenant_id,
            title=(
                (
                    "Reminder: agents need a decision",
                    "Erinnerung: Agents brauchen eine Entscheidung",
                )
                if remind
                else ("Agents need a decision", "Agents brauchen eine Entscheidung")
            ),
            body=(
                f"{en_who}{still} need{'s' * (n == 1)} a decision on who may ask them, "
                f"by {en_day}.",
                f"{de_who} {'brauchen' if n != 1 else 'braucht'} bis {de_day} "
                f"{'noch ' * remind}eine Entscheidung, wer sie fragen darf.",
            ),
            link="/governance",
            classification="internal",
        )

    failed: list[uuid.UUID] = []
    administrators_told = await _guarded(db, f"agents under review in {tenant_id}", _hook)
    owners_asked = await _guarded(
        db,
        f"people's own agents under review in {tenant_id}",
        lambda: _tell_owners(db, tenant_id=tenant_id, now=now, failed=failed),
    )
    return administrators_told and owners_asked and not failed


def _what_ends(name: str, day: dt.datetime, ending: Ending) -> Localized:
    """One sentence per kind of change, only for what the agent really loses."""

    def named(losses: list[Loss], part: str) -> str:
        return ", ".join(part * loss.partly + loss.system.label for loss in losses)

    en: list[str] = []
    #: German puts the verb before the subject in the first sentence.
    de: list[tuple[str, str]] = []
    if ending.others:
        en.append(f"no longer gives other people data from {named(ending.others, 'parts of ')}.")
        lost = named(ending.others, "Teilen von ")
        de.append(("gibt", f"anderen Personen keine Daten mehr aus {lost}."))
    if ending.needs_login:
        lost = named(ending.needs_login, "parts of ")
        en.append(f"needs your own login for {lost} in your own chats.")
        lost = named(ending.needs_login, "Teile von ")
        de.append(("braucht", f"in deinen eigenen Chats deinen eigenen Zugang für {lost}."))
    if ending.gone:
        en.append(f"no longer reaches {named(ending.gone, 'parts of ')} in your own chats.")
        lost = named(ending.gone, "Teile von ")
        de.append(("erreicht", f"{lost} in deinen eigenen Chats nicht mehr."))
    (verb, rest), *further = de
    return (
        f"From {day.day} {day:%B %Y} your agent {name} " + " It ".join(en),
        " ".join(
            [
                f"Ab {day:%d.%m.%Y} {verb} dein Agent {name} {rest}",
                *(f"Er {verb} {rest}" for verb, rest in further),
            ]
        ),
    )


async def _tell_owners(
    db: AsyncSession, *, tenant_id: uuid.UUID, now: dt.datetime, failed: list[uuid.UUID]
) -> None:
    """`failed`: collects the owners it could not tell."""
    from oc8.agent.harness.prompts import resolve_timezone
    from oc8.data_rights.review import waiting_personal_agents

    zone = await db.scalar(select(m.Organization.timezone).where(m.Organization.id == tenant_id))
    member = m.OrgMember
    for owner, waiting in await waiting_personal_agents(db, tenant_id, now):
        remind = min(end for _, end, _ in waiting) - now <= _REVIEW_REMINDER
        if owner.data_rights_review_told_at is not None and not remind:
            continue
        column = (
            member.data_rights_review_reminded_at if remind else member.data_rights_review_told_at
        )

        async def _tell(
            owner_id: uuid.UUID = owner.id,
            waiting: list[tuple[m.Agent, dt.datetime, Ending]] = waiting,
            column: Any = column,
            remind: bool = remind,
        ) -> None:
            # As for the administrators: of several workers one gets the row.
            mine = await db.scalar(
                update(member)
                .where(member.id == owner_id, column.is_(None))
                .values({column: now})
                .returning(member.id)
                .execution_options(synchronize_session=False)
            )
            if mine is None:
                return
            for agent, until, ending in waiting:
                day = until.astimezone(resolve_timezone(zone or "UTC")[1])
                await notify(
                    db,
                    tenant_id=tenant_id,
                    member_ids=[owner_id],
                    kind="data_rights.review",
                    subject_id=agent.id,
                    title=(
                        (
                            "Reminder: your agent's access to data will change",
                            "Erinnerung: Der Datenzugriff deines Agents ändert sich",
                        )
                        if remind
                        else (
                            "Your agent's access to data will change",
                            "Der Datenzugriff deines Agents ändert sich",
                        )
                    ),
                    body=_what_ends(agent.name, day, ending),
                    link=f"/agents/{agent.id}",
                    classification="internal",
                )

        if not await _guarded(db, f"the own agents of {owner.id}", _tell):
            failed.append(owner.id)
