"""Telling every bound approver that something is waiting (§5.6).

Best-effort by design, in both directions:

* a messenger that is down must never stop an approval from being RAISED. The
  inbox is the system of record and it is always there; an approval that failed
  to send is a nuisance, an approval that failed to exist is a lost decision.
* a delivery that fails is logged, not retried forever. The escalation ladder in
  §5.5 already re-notifies unactioned requests, so a second mechanism here would
  only produce duplicate messages for the same silence.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import logging
import uuid
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import AsyncExitStack
from dataclasses import replace
from typing import Any, Final

from sqlalchemy import String, cast, select
from sqlalchemy import text as sql_text
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agent.decision_followup import option_labels
from oc8.authz.off_request import off_request_rights
from oc8.authz.scope import ChannelActor, scope_for_binding
from oc8.channels import binding
from oc8.channels.base import ApprovalChannel
from oc8.channels.binding import BindingError, redeem_code
from oc8.channels.content import (
    WAITS,
    card_content,
    content_mark,
    for_channel,
    only_in_oc8,
)
from oc8.channels.notice import (
    ApprovalNotice,
    ChannelDecision,
    ChannelFreeText,
    ChannelLink,
    NoticeOption,
    outranks,
)
from oc8.channels.replies import classification_of_card
from oc8.channels.secrets_shown import safe_text
from oc8.config import get_settings
from oc8.db.session import tenant_session
from oc8.guardrails.card_rule import may_edit_agent
from oc8.learning.rule_signals import card_key
from oc8.learning.rule_suggestions import (
    open_suggestions,
    suggestion_key,
    suggestion_row_words,
    visible_to,
)
from oc8.runtime import job_record
from oc8.tenants.activity import TenantInactive

logger = logging.getLogger(__name__)

#: The one thing this door ever says when it says no. Named once so the five
#: places that raise it cannot drift into five distinguishable sentences --
#: `tests/channels/test_channel_decision_is_scoped.py` compares two of them for
#: string equality, because a bot that tells refusals apart is a bot that answers
#: "does this approval exist" to anybody who found its address.
REFUSED = "this sender may not decide anything here"


def notice_for(
    approval: m.ApprovalRequest, *, classification: str = "restricted"
) -> ApprovalNotice:
    """The neutral description of one request. Nothing messenger-shaped here. What a channel
    may be given of it is `content.for_channel`'s to say.

    `classification`: how sensitive it is (`replies.classification_of_card`). Not told, it
    counts as the highest there is.

    A person's own web card (`is_member_web_card`) has all there is to it in its fields.
    One their rule no longer answers says so (`shown_again`: told after it was raised)."""
    from oc8.approvals.repo import RULE_LIMIT_KEY, RULE_LIMIT_TEXT, is_member_web_card

    content = card_content(approval)
    payload = approval.payload if isinstance(approval.payload, dict) else {}
    words: list[str] = []
    if not is_member_web_card(approval):
        # What a call would do is in its fields, its files too; previews stay in oc8.
        said = (payload.get("preview"), approval.detail)
        words = [part for part in dict.fromkeys(said) if isinstance(part, str) and part]
    if payload.get(RULE_LIMIT_KEY) is True:
        words.append(RULE_LIMIT_TEXT)
    labels = option_labels(approval) if approval.action_type == "decision" else {}
    masked = False

    def safe(text: str) -> str:
        nonlocal masked
        shown = safe_text(text)
        masked = masked or shown != text
        return shown

    notice = ApprovalNotice(
        approval_id=approval.id,
        tenant_id=approval.tenant_id,
        title=safe(approval.title or WAITS),
        detail=safe("\n".join(words)),
        amount_text=safe(approval.amount_text or ""),
        # `option_labels` returns the whole option object; a channel falls back to the
        # key so an option authored without a label is still answerable rather than
        # invisible. With its detail: the run that carries it out is told that too.
        options=tuple(
            NoticeOption(
                key=key,
                label=safe(str(option.get("label") or key)),
                detail=safe(str(option.get("detail") or "")),
            )
            for key, option in labels.items()
        ),
        expires_at=approval.expires_at,
        classification=classification,
        record_url=safe(approval.record_url or ""),
        fields=content.fields,
        mark=content_mark(approval),
        open_url=link_to_card(approval.id),
    )
    if only_in_oc8(approval):
        return notice.redacted()
    return replace(notice, may_approve=content.complete and not masked)


def link_to_card(approval_id: uuid.UUID) -> str:
    """Where a card is read in full and decided in oc8."""
    return f"{get_settings().frontend_base_url.rstrip('/')}/approvals?approval={approval_id}"


def _audience(approval: m.ApprovalRequest) -> tuple[bool, uuid.UUID | None]:
    """Whether this card may be on a messenger at all, and the one member it
    goes to when it is a person's own: `(allowed, only_member)`.

    A member-owned card (`approvals.repo.is_member_owned`) is its person's
    alone, so it goes to that person's own phone only, and to none where a yes would open
    nothing (`goes_to_its_persons_phone`). One whose member cannot be read reaches nobody
    (fail closed). Every other card: the department decides (`None`)."""
    from oc8.approvals.repo import (
        direct_access_owner,
        goes_to_its_persons_phone,
        is_member_owned,
    )

    if not is_member_owned(approval):
        return True, None
    owner = direct_access_owner(approval)
    if owner is None or not goes_to_its_persons_phone(approval):
        return False, None
    return True, owner


#: For who decides it without a part of it (`approvals.content.Kept`).
PART_WAITS: Final = (
    "Eine Entscheidung wartet. Ein Teil davon ist nur für eine andere Person bestimmt und "
    "wird hier nicht gezeigt."
)
#: The same while a system it was worded from is blocked (`approvals.content.sent_and_blocked`).
BLOCKED_WAITS: Final = (
    "Eine Entscheidung wartet. Ihr Inhalt stammt aus einem System, das die Administration "
    "gerade gesperrt hat. Bis die Sperre endet, kann sie nur abgelehnt werden."
)
_WAS_ASKED: Final = "Eine Freigabe"


#: How long somebody can be written to on a channel that may only answer
#: (`ChannelCapabilities.unsolicited`), from when they last wrote.
_ANSWER_WINDOW: Final = dt.timedelta(hours=24)


def may_write_first(impl: Any, link: m.ApprovalChannelBinding) -> bool:
    """Whether something nobody asked for just now may be sent to the account: on a channel
    that may only answer, not once its person is known to have been silent for a day. It would
    fail there; the request waits in oc8. A link made before oc8 noted when it was last used
    is tried: a refusal harms nothing."""
    if impl.capabilities().unsolicited:
        return True
    last = link.last_used_at
    return last is None or dt.datetime.now(dt.UTC) - last <= _ANSWER_WINDOW


async def _say_that_it_waits(channel: Any, external_id: str) -> str | None:
    """To somebody a channel may not write to first: the one thing it may send all the same,
    if it has it, which says that something waits and nothing about it. None: nothing sent."""
    outside = getattr(channel, "notify_outside_window", None)
    if outside is None:
        return None
    try:
        return await outside(external_id=external_id) or ""
    except Exception:
        logger.warning(
            "channel %s refused the notice that something waits", channel.channel_id, exc_info=True
        )
        return None


def may_be_sent(impl: Any, external_id: str) -> bool:
    """Only to a linked account that is a chat with one person alone (`is_direct`,
    `channels.base`): whatever goes out here is for that person. Links with a group were
    made before a direct chat was asked for. A capa that cannot say it is sent nothing."""
    is_direct = getattr(impl, "is_direct", None)
    if is_direct is None:
        _warn_of_capa_without_is_direct(impl)
        return False
    return is_direct(external_id) is True


def has_to_be_linked_again(impl: Any, external_id: str) -> bool:
    """Whether the account is known to be a group. Linking again helps neither where the
    channel is gone nor where its capa cannot say so."""
    return getattr(impl, "is_direct", None) is not None and not may_be_sent(impl, external_id)


def reaches(channels: Mapping[str, Any]) -> Callable[[m.ApprovalChannelBinding], bool]:
    """Whether anything can be sent to a link, given the organisation's channels as they are
    now: not on one that is switched off, nor to a group (`may_be_sent`)."""

    def _reaches(link: m.ApprovalChannelBinding) -> bool:
        impl = channels.get(link.channel)
        if impl is None or link.external_id is None:
            return False
        try:
            return may_be_sent(impl, link.external_id)
        except Exception:
            logger.warning("channel %s could not say who reads it", link.channel, exc_info=True)
            return False

    return _reaches


#: The kinds of channel that were warned of in this process.
_CANNOT_SAY_DIRECT: set[str] = set()


def carries_content(impl: Any) -> bool:
    """Whether the channel is cleared for what oc8 usually says, or gets a hint only."""
    try:
        return may_carry(impl, "internal")
    except Exception:
        logger.warning("a channel could not say what it may carry", exc_info=True)
        return False


def _warn_of_capa_without_is_direct(impl: Any) -> None:
    kind = f"{type(impl).__module__}.{type(impl).__qualname__}"
    if kind in _CANNOT_SAY_DIRECT:
        return
    _CANNOT_SAY_DIRECT.add(kind)
    logger.warning(
        "channel %s (%s) has no `is_direct`, so nothing is sent on it; "
        "see docs/developer/plugin-types.md",
        getattr(impl, "channel_id", "unknown"),
        kind,
    )


async def _may_not_read(
    db: AsyncSession, approval: m.ApprovalRequest, people: list[m.ApprovalChannelBinding]
) -> dict[uuid.UUID, str]:
    """The bindings of those who may not read what the card says
    (`approvals.content`), and what they are told in its place: a seat that only
    looks on is told of it too, and a decided card is no longer its deciders'."""
    from oc8.approvals.content import in_part_for_one_alone, sent_and_blocked, withheld_from
    from oc8.notifications.events import approval_deciders

    unread = {
        person.id: WAITS
        for person in people
        if await withheld_from(db, [approval], member_id=person.member_id)
    }
    if unread and approval.status == "pending":
        deciders = set(await approval_deciders(db, approval))
        part = None
        if await sent_and_blocked(db, [approval]):
            part = BLOCKED_WAITS
        elif await in_part_for_one_alone(db, [approval]):
            part = PART_WAITS
        for person in people:
            if person.id not in unread or person.member_id not in deciders:
                continue
            if part is not None:
                unread[person.id] = part
            elif await _decides_from_here(db, approval, person):
                del unread[person.id]
    return unread


async def _decides_from_here(
    db: AsyncSession, approval: m.ApprovalRequest, person: m.ApprovalChannelBinding
) -> bool:
    """`approval_deciders` counts the role of the last sign-in, however long ago that
    was. It opens nothing on a phone, where it decides nothing."""
    member = await binding.member_now(db, person.member_id) if person.member_id else None
    if member is None:
        return False
    rights = await off_request_rights(db, member)
    if _audience(approval)[1] is not None:
        return rights.may_decide_own
    return rights.scope.may_decide(approval.department_id)


async def _messenger_muted(
    db: AsyncSession, tenant_id: uuid.UUID, member_ids: list[uuid.UUID | None]
) -> set[uuid.UUID]:
    """The members who turned messenger off for new approvals
    (`approval.created` in their notification settings)."""
    ids = [mid for mid in member_ids if mid is not None]
    if not ids:
        return set()
    s = m.MemberNotificationSetting
    rows = await db.execute(
        select(s.member_id).where(
            s.tenant_id == tenant_id,
            s.member_id.in_(ids),
            s.kind == "approval.created",
            s.messenger_enabled.is_(False),
        )
    )
    return set(rows.scalars())


class _Hints:
    """The rule-suggestion hint for one announcement, looked up lazily and once.

    Every read runs on a session of its own (`tenant_session`), never the
    caller's: a database error here must not abort the transaction that is
    raising the approval, and a SAVEPOINT would fire after-commit hooks early.
    The agent and its open suggestion are loaded once, not per recipient and
    channel. Any failure means no hint, never a missed delivery."""

    def __init__(self, approval: m.ApprovalRequest) -> None:
        self._approval = approval
        self._stack = AsyncExitStack()
        self._db: AsyncSession | None = None
        self._agent: m.Agent | None = None
        self._row: m.RuleSuggestion | None = None
        self._hint: tuple[str, str] | None = None
        self._loaded = False
        self._broken = False

    async def _load(self) -> None:
        self._loaded = True
        key = card_key(self._approval)
        if key is None or self._approval.agent_id is None:
            return
        self._db = await self._stack.enter_async_context(tenant_session(self._approval.tenant_id))
        agent = await self._db.get(m.Agent, self._approval.agent_id)
        if agent is None:
            return
        rows = await open_suggestions(self._db, agent=agent)
        row = next((r for r in rows if suggestion_key(r) == key), None)
        if row is None:
            return
        base = get_settings().frontend_base_url.rstrip("/")
        self._agent = agent
        self._row = row
        self._hint = (
            "💡 Vorschlag aus deinen Freigaben: " + suggestion_row_words(row)["de"],
            f"{base}/agents/{agent.id}?tab=guardrails",
        )

    async def for_member(self, member_id: uuid.UUID) -> tuple[str, str] | None:
        """The hint and link for one recipient, or None: only someone who may
        edit the agent and see what the suggestion is from is told, and the
        text carries the suggested bound at most, never approved or rejected
        values or names."""
        if self._broken:
            return None
        try:
            if not self._loaded:
                await self._load()
            if self._hint is None or self._agent is None or self._row is None or self._db is None:
                return None
            member = await self._db.get(m.OrgMember, member_id)
            if member is None:
                return None
            read_role = (await off_request_rights(self._db, member)).read_role
            if not await may_edit_agent(
                self._db, member_id=member_id, agent=self._agent, token_role=read_role
            ):
                return None
            if not await visible_to(self._db, [self._row], member_id=member_id):
                return None
            return self._hint
        except Exception:
            self._broken = True
            logger.warning(
                "could not build a suggestion hint for %s", self._approval.id, exc_info=True
            )
            if self._db is not None:
                try:
                    await self._db.rollback()
                except Exception:
                    pass
            return None

    async def close(self) -> None:
        try:
            await self._stack.aclose()
        except Exception:
            logger.warning("closing the suggestion hint session failed", exc_info=True)


async def announce(
    db: AsyncSession,
    approval: m.ApprovalRequest,
    *,
    channels: dict[str, ApprovalChannel],
) -> dict[str, dict[str, str]]:
    """Tell everyone bound to an enabled channel, each on one (`binding.channel_for`).

    Returns channel -> {account: message handle}, the handle empty where the
    channel gave none or failed, as the card may have arrived. Keyed by ACCOUNT, not by
    position: `close_out` runs after a human has had time to act, and by then
    somebody may have bound or revoked an account -- pairing two lists by index
    would then withdraw the wrong message from the wrong chat.

    Never raises. A caller is in the middle of parking an agent's run; nothing
    about a chat bot is allowed to interfere with that.
    """
    allowed, only_member = _audience(approval)
    if not allowed:
        return {}
    notice = notice_for(approval, classification=await classification_of_card(db, approval))
    handles: dict[str, dict[str, str]] = {}
    hints = _Hints(approval)
    try:
        await _announce_to(
            db, approval, channels, notice, allowed_only=only_member, hints=hints, handles=handles
        )
    finally:
        await hints.close()
    return handles


async def _announce_to(
    db: AsyncSession,
    approval: m.ApprovalRequest,
    channels: dict[str, ApprovalChannel],
    notice: ApprovalNotice,
    *,
    allowed_only: uuid.UUID | None,
    hints: _Hints,
    handles: dict[str, dict[str, str]],
) -> None:
    told = (approval.payload or {}).get("channel_handles") or {}
    # Asked once per member: whoever writes from another messenger while the first is being
    # told would else be told on both, or on neither.
    goes_to: dict[uuid.UUID, m.ApprovalChannelBinding] = {}
    for channel_id, channel in channels.items():
        try:
            caps = channel.capabilities()
            # Not what goes there as a hint to everybody, whatever its class (`only_in_oc8`).
            if not notice.content_withheld and for_channel(notice, caps).content_withheld:
                logger.info(
                    "approval %s goes to %s as a pointer: it is %s, up to %s goes there",
                    approval.id,
                    channel_id,
                    notice.classification,
                    caps.max_classification,
                )
            people = await binding.recipients(
                db,
                tenant_id=approval.tenant_id,
                channel=channel_id,
                # Being told is a disclosure too: the notice carries the title and
                # the amount. A fan-out that ignored this put Engineering's held
                # tool call on every phone in the company before anybody decided
                # anything.
                department_id=approval.department_id,
                action_type=approval.action_type,
                # A person's own card: their phone, nobody else's.
                only_member=allowed_only,
            )
            goes_to |= await binding.chosen_links(
                db,
                tenant_id=approval.tenant_id,
                member_ids={p.member_id for p in people if p.member_id} - goes_to.keys(),
                reaches=reaches(channels),
            )
            here = {link.id for link in goes_to.values()}
            people = [p for p in people if p.id in here]
            unread = await _may_not_read(db, approval, people)
            muted = await _messenger_muted(db, approval.tenant_id, [p.member_id for p in people])
            for person in people:
                if person.external_id is None or person.member_id in muted:
                    continue
                if not may_write_first(channel, person):
                    waits = told.get(channel_id, {}).get(person.external_id)
                    if waits is None:
                        waits = await _say_that_it_waits(channel, person.external_id)
                        logger.info(
                            "approval %s: a %s recipient has not written for a day, %s",
                            approval.id,
                            channel_id,
                            "told that something waits" if waits is not None else "told nothing",
                        )
                    if waits is not None:
                        handles.setdefault(channel_id, {})[person.external_id] = waits
                    continue
                measure = getattr(channel, "text_size", None)
                personal = for_channel(
                    notice, caps, text_size=measure, unread=unread.get(person.id)
                )
                if (
                    caps.renders_hint
                    and person.id not in unread
                    and not personal.content_withheld
                    and person.member_id is not None
                ):
                    found = await hints.for_member(person.member_id)
                    if found is not None:
                        personal = for_channel(notice, caps, text_size=measure, hint=found)
                try:
                    handle = await channel.deliver(personal, external_id=person.external_id)
                except Exception:
                    # One approver unreachable is not everybody unreachable.
                    logger.warning(
                        "approval %s could not be delivered to a %s recipient",
                        approval.id,
                        channel_id,
                        exc_info=True,
                    )
                    # Nor does an error say that nothing arrived: noted as sent without a
                    # handle, so that it is closed there as well as the channel can.
                    handle = None
                handles.setdefault(channel_id, {})[person.external_id] = handle or ""
        except Exception:
            logger.warning(
                "approval channel %s failed while announcing %s",
                channel_id,
                approval.id,
                exc_info=True,
            )


async def close_out(
    db: AsyncSession,
    approval: m.ApprovalRequest,
    *,
    channels: dict[str, ApprovalChannel],
    outcome: str,
    handles: dict[str, dict[str, str]] | None = None,
) -> None:
    """Withdraw the question everywhere it is still standing: from the accounts in
    `handles` (what `announce` returned), wherever a new card of theirs would go by now.
    Without `handles` nobody knows where it went, and all who may have it are told.

    Called after a decision arrives, whichever channel carried it. Without this
    the request sits in the other chats looking open, and the next person to
    answer is told they were too late by a system that could have said so.
    """
    allowed, only_member = _audience(approval)
    if not allowed:
        # Never announced, so nothing to withdraw -- and a "decided" post to
        # a phone that never had the question would carry the person's title.
        return
    notice = notice_for(approval, classification=await classification_of_card(db, approval))
    for channel_id, channel in channels.items():
        try:
            caps = channel.capabilities()
            # The same RULE the announcement used, recomputed -- which is not the
            # same thing as the same audience, and the difference is stated rather
            # than glossed. A seat revoked between the announcement and the decision
            # keeps a message that still reads as pending; one granted in between
            # was sent nothing, so there is nothing to withdraw.
            people = await binding.recipients(
                db,
                tenant_id=approval.tenant_id,
                channel=channel_id,
                department_id=approval.department_id,
                action_type=approval.action_type,
                only_member=only_member,
                to_answer=False,
            )
            unread = await _may_not_read(db, approval, people)
            known = handles.get(channel_id) or {} if handles is not None else {}
            for person in people:
                if person.external_id is None or not may_be_sent(channel, person.external_id):
                    continue
                if handles is not None and person.external_id not in known:
                    continue
                if not may_write_first(channel, person):
                    logger.info(
                        "approval %s stays open on %s: its recipient has not written for a day",
                        approval.id,
                        channel_id,
                    )
                    continue
                await channel.withdraw(
                    # A channel may redraw its message with this: no more than
                    # the announcement was allowed to say.
                    for_channel(
                        notice,
                        caps,
                        text_size=getattr(channel, "text_size", None),
                        unread=_WAS_ASKED if person.id in unread else None,
                    ),
                    external_id=person.external_id,
                    handle=known.get(person.external_id) or None,
                    outcome=outcome,
                )
        except Exception:
            logger.warning(
                "approval channel %s could not withdraw %s", channel_id, approval.id, exc_info=True
            )


async def _who_taps(
    db: AsyncSession, *, tenant_id: uuid.UUID, channel: str, external_id: str
) -> ChannelActor | None:
    """The person a messenger's account speaks for, as they are now.

    This door has no token, so only what is stored counts: the member the binding was issued
    for, their assigned role, their `all_departments` flag and their live seats. None for an
    unknown account, a binding with no member, a removed member and a member in another
    tenant alike."""
    who = await binding.resolve(db, tenant_id=tenant_id, channel=channel, external_id=external_id)
    if who is None:
        return None
    member, scope = await scope_for_binding(db, who)
    if member is None:
        return None
    return ChannelActor(binding=who, member=member, scope=scope, via=channel)


async def decision_from(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    channel_id: str,
    external_id: str,
    approval_id: uuid.UUID,
    verdict: str,
    option_key: str | None = None,
    reason: str | None = None,
    option_index: int | None = None,
    mark: str = "",
) -> Any:
    """An answer that arrived over a channel, taken through the SAME path as the
    inbox (`oc8.approvals.decide_approval`).

    Returns the `DecisionResult`. Raises `PermissionError` with ONE sentence for
    every refusal there is: unknown sender, a binding that names nobody, a person
    who has been removed, an approval that does not exist, and an approval in a
    department this person does not stand in. They are indistinguishable on
    purpose -- the approval id travels in the callback data of every message the
    phone has ever received, so a refusal that told them apart would make the bot
    a directory of which approvals exist and whose they are.

    Until this slice the only question asked was whether a live binding existed,
    so any bound phone in the tenant could decide every approval in it.
    """
    from oc8.approvals import NotYourSayAtAll, decide_approval
    from oc8.approvals.repo import load_for_actor

    actor = await _who_taps(db, tenant_id=tenant_id, channel=channel_id, external_id=external_id)
    if actor is None:
        raise PermissionError(REFUSED)
    member, scope = actor.member, actor.scope

    approval = await load_for_actor(db, approval_id, actor=actor)
    if approval is None or approval.tenant_id != tenant_id:
        raise PermissionError(REFUSED)
    # `load_for_actor` answers may_VIEW; a dept_viewer may be told and may not
    # answer. Checked here rather than left to `decide_approval` because the
    # funnel's refusal is a different exception with a different message, and at
    # this door every refusal has to read the same.
    allowed, only_member = _audience(approval)
    if not allowed:
        # A person's card that was never sent here (a direct-access offer):
        # decided in oc8 only, even by them.
        raise PermissionError(REFUSED)
    if only_member is not None:
        # A person's own card: no department decides it, so `may_decide`
        # (None = tenant-wide) is not its question. Its owner alone, the same
        # check `load_for_actor` made and `decide_approval` makes again -- while they
        # may still do anything here at all.
        if member.id != only_member or not (await off_request_rights(db, member)).may_decide_own:
            raise PermissionError(REFUSED)
    elif not scope.may_decide(approval.department_id):
        raise PermissionError(REFUSED)

    try:
        return await decide_approval(
            db,
            approval,
            decision=verdict,
            tenant_id=tenant_id,
            actor=actor,
            reason=reason,
            option=option_key,
            option_index=option_index,
            mark=mark,
        )
    except NotYourSayAtAll as exc:
        # Collapsed into this door's ONE refusal, rather than allowed out with the
        # permission it names. `NotYourSayAtAll` is answerable out loud over HTTP
        # -- the caller is looking at his own queue -- but here the approval id
        # travels in the callback data of every message the phone has ever
        # received, so a refusal that read differently would tell a sender which
        # of those ids are budget incidents and which are held tool calls.
        #
        # It is REACHABLE and always will be: no `ChannelActor` holds a
        # tenant-wide permission, because a messenger message carries no token, so
        # every `budget_incident` and every `hire_agent` tapped from a phone lands
        # here however unrestricted its sender is.
        raise PermissionError(REFUSED) from exc


async def tell_sender(impl: Any, external_id: str, text: str) -> None:
    """Tell the sender what happened, if the plugin can. Best-effort: the
    decision is already recorded and a silent bot must not undo it."""
    say = getattr(impl, "say", None)
    if say is None or not may_be_sent(impl, external_id):
        return
    try:
        await say(external_id, text)
    except Exception:
        logger.warning("could not reply on an approval channel", exc_info=True)


#: Sent instead of an Assistant-produced reply when the channel's own
#: max_classification is below what that reply is treated as. Deliberately
#: still sent, same reasoning as ApprovalNotice.redacted(): that an answer is
#: waiting is worth saying even when the answer itself is not.
_CONTENT_WITHHELD = "I have a reply, but this channel isn't cleared for it -- check oc8."


def may_carry(impl: Any, classification: str) -> bool:
    """Whether a channel may be sent words this sensitive: up to its ceiling, and
    never restricted ones, which only a local model may read, whatever it is set to."""
    return classification != "restricted" and not outranks(
        classification, impl.capabilities().max_classification
    )


async def tell_sender_gated(
    impl: Any,
    external_id: str,
    text: str,
    classification: str = "internal",
    *,
    withheld_text: str | None = None,
) -> None:
    """Like `tell_sender`, but for content that carries the same weight as an
    approval's `detail` -- gated by the channel's own `max_classification` (`may_carry`),
    the check `announce()` applies to approvals (`outranks`,
    `notice.py`). A fixed sentence -- the ack, a park or failure notice -- is
    `internal`. What quotes a run is as
    sensitive as what the run read (`channels.replies`). A fresh channel
    (`max_classification` defaults to `public`) therefore carries none of it
    until an operator explicitly widens it -- the same friction `announce()`
    already applies, now applied consistently to this door too.

    `classification` is for a caller that does know better -- a member
    notification about an approval carries that approval's own value.

    `withheld_text` is a caller's own neutral line for any channel (an agent
    notification: the agent's name and the bell path, nothing the model
    wrote); sent above the ceiling in place of the bare notice."""
    if not may_carry(impl, classification):
        text = withheld_text or _CONTENT_WITHHELD
    await tell_sender(impl, external_id, text)


_CONNECTED: Final = "Connected. Approvals will arrive here from now on."
_CONNECTED_ELSEWHERE: Final = (
    "Connected. You can write to Oscar here. Approvals go on arriving on {channel}; "
    "you can change that in your profile."
)


async def bind_from_link(
    db: AsyncSession, impl: Any, *, tenant_id: uuid.UUID, channel: str, link: ChannelLink
) -> bool:
    """Redeem a one-time link code a person sent the bot into a live binding.
    Returns whether it was a message of an account linked already, and accepted.
    Reused identically by the inbound webhook and the poll-based ingress
    (`oc8.channels.poll`) -- whichever delivery mechanism a platform uses,
    the code itself is turned into a binding the same way."""
    try:
        row = await redeem_code(
            db,
            tenant_id=tenant_id,
            channel=channel,
            code=link.code,
            external_id=link.external_id,
        )
        connected = _CONNECTED
        if row.member_id is not None:
            from oc8.channels.registry import channels_for_tenant, label_of

            receiving = await binding.channel_for(
                db,
                tenant_id=tenant_id,
                member_id=row.member_id,
                reaches=reaches(await channels_for_tenant(db, tenant_id=tenant_id)),
            )
            if receiving is not None and receiving.id != row.id:
                connected = _CONNECTED_ELSEWHERE.format(channel=label_of(receiving.channel))
        await db.commit()
        await tell_sender(impl, link.external_id, connected)
        return False
    except BindingError:
        await db.rollback()
        # A platform reads any single word as a possible code, so a linked
        # member's "Danke" lands here. From an account already linked it is a
        # sentence for the Assistant; a code from it was not valid anyway.
        # Only a live binding counts, so a stranger still hears exactly what
        # an invalid code gets, and the non-oracle property holds. The
        # rollback ended the transaction-local tenant binding: re-bind first,
        # or RLS shows no binding at all.
        await db.execute(
            sql_text("SELECT set_config('app.tenant_id', :tid, true)"), {"tid": str(tenant_id)}
        )
        bound = await binding.resolve(
            db, tenant_id=tenant_id, channel=channel, external_id=link.external_id
        )
        if bound is not None:
            return await bind_from_free_text(
                db,
                impl,
                tenant_id=tenant_id,
                channel=channel,
                text=ChannelFreeText(text=link.code, external_id=link.external_id),
            )
        # The same sentence whatever went wrong -- expired, spent, never issued.
        # Anything more specific turns the bot into an oracle for live codes.
        await tell_sender(impl, link.external_id, "This code is not valid.")
        return False


#: Said to who may decide a card whose approval changes nothing any more, by why
#: (`approvals.EffectRefused.code`). The card stays open.
_NOT_RECORDED: Final[Mapping[str, str]] = {
    "": "That couldn't be recorded.",
    "direct_access_revoked": (
        "The access this needs was taken back meanwhile, so nothing was done. You can still "
        "reject it."
    ),
    "direct_access_blocked": (
        "An administrator no longer allows Oscar to use this system, so nothing was done. "
        "You can still reject it."
    ),
    "system_blocked": (
        "This comes from a system an administrator has blocked, so nothing was done. Until the "
        "block ends you can only reject it."
    ),
    "expired": "The time to approve this is over, so nothing was done. You can still reject it.",
}

#: How often a card that says the same is shown again to somebody who taps its old buttons.
_AGAIN_AFTER: Final = dt.timedelta(minutes=1)


async def apply_decision(
    db: AsyncSession, impl: Any, *, tenant_id: uuid.UUID, channel: str, decision: ChannelDecision
) -> bool:
    """An approve/reject tapped on a channel, taken through `decision_from`
    and reported back to the sender. Returns whether it was recorded. Reused
    identically by the inbound webhook and the poll-based ingress."""
    from oc8.approvals import (
        AlreadyDecided,
        ApprovalError,
        EffectRefused,
        NoSuchAnswer,
        NotAsShown,
        NotYourDepartment,
        NotYourSayAtAll,
        OnlyReject,
    )

    try:
        result = await decision_from(
            db,
            tenant_id=tenant_id,
            channel_id=channel,
            external_id=decision.external_id,
            approval_id=decision.approval_id,
            verdict=decision.verdict,
            option_key=decision.option_key,
            option_index=decision.option_index,
            mark=decision.mark,
            reason=decision.reason,
        )
    # `NotYourDepartment` is the funnel's defence in depth and is unreachable
    # while `decision_from` checks `may_decide` first. Answered with the SAME
    # sentence anyway: if that pre-check ever drifts, the bot must still not
    # start telling "not yours" apart from "no such approval".
    except (PermissionError, NotYourDepartment, NotYourSayAtAll):
        await db.rollback()
        await tell_sender(impl, decision.external_id, "You're not authorized to decide this.")
        return False
    except AlreadyDecided as exc:
        await db.rollback()
        when = f" ({exc.decided_at:%d.%m. %H:%M})" if exc.decided_at else ""
        await tell_sender(impl, decision.external_id, f"Already decided: {exc.status}{when}.")
        return False
    except OnlyReject as exc:
        await db.rollback()
        await tell_sender(impl, decision.external_id, str(exc))
        return False
    except (NoSuchAnswer, NotAsShown) as exc:
        await db.rollback()
        said = f"{exc} {link_to_card(decision.approval_id)}"
        await tell_sender(impl, decision.external_id, said)
        if isinstance(exc, NotAsShown):
            await _show_again(
                db,
                impl,
                tenant_id=tenant_id,
                channel=channel,
                external_id=decision.external_id,
                approval_id=decision.approval_id,
            )
        return False
    except ApprovalError as exc:
        await db.rollback()
        # Only who may decide the card gets here, so the reason is theirs to know.
        code = exc.code if isinstance(exc, EffectRefused) else ""
        await tell_sender(impl, decision.external_id, _NOT_RECORDED.get(code, _NOT_RECORDED[""]))
        return False

    run_id = result.resumed_run_id
    await db.commit()
    if run_id is not None:
        # Published only after the commit: a stream entry whose run row is not
        # yet visible is a run a worker picks up and cannot find.
        from oc8.runtime.intake import publish_run

        await publish_run(run_id=run_id, tenant_id=tenant_id)
    await tell_sender(impl, decision.external_id, f"Recorded: {result.approval.status}.")
    return True


async def _once_in_a_while(
    db: AsyncSession, approval: m.ApprovalRequest, *, member_id: uuid.UUID
) -> bool:
    """Whether the card, as it is now, may be shown to them again, and if so notes that it
    was: one that changed since is another one. Reads and locks the card afresh."""
    from oc8.approvals.repo import merge_pending_payload, pending_card_locked

    here: dict[str, Any] = {"tenant_id": approval.tenant_id, "approval_id": approval.id}
    if not await pending_card_locked(db, **here):
        return False
    await db.refresh(approval)
    raw = approval.payload.get("shown_again")
    before = raw if isinstance(raw, dict) else {}
    now, mark = dt.datetime.now(dt.UTC), content_mark(approval)
    theirs = before.get(str(member_id))
    lately = {
        shown: at
        for shown, at in (theirs if isinstance(theirs, dict) else {}).items()
        if now - dt.datetime.fromisoformat(at) < _AGAIN_AFTER
    }
    if mark in lately:
        return False
    noted = {**before, str(member_id): {**lately, mark: now.isoformat()}}
    await merge_pending_payload(db, **here, merge={"shown_again": noted})
    return True


async def _show_again(
    db: AsyncSession,
    impl: Any,
    *,
    tenant_id: uuid.UUID,
    channel: str,
    external_id: str,
    approval_id: uuid.UUID,
) -> None:
    """The card as it is now, to somebody who answered an older message of it. They may
    decide it: nobody else gets as far as being told. Best-effort, as announcing is."""
    from oc8.approvals.repo import load_for_actor, merge_pending_payload

    try:
        # The rollback ended the transaction the tenant was bound in.
        await db.execute(
            sql_text("SELECT set_config('app.tenant_id', :tid, true)"), {"tid": str(tenant_id)}
        )
        actor = await _who_taps(db, tenant_id=tenant_id, channel=channel, external_id=external_id)
        if actor is None or not may_be_sent(impl, external_id):
            return
        approval = await load_for_actor(db, approval_id, actor=actor)
        if approval is None or approval.status != "pending":
            return
        if not await _once_in_a_while(db, approval, member_id=actor.member.id):
            await db.rollback()
            return
        unread = await _may_not_read(db, approval, [actor.binding])
        classification = await classification_of_card(db, approval)
        shown = for_channel(
            notice_for(approval, classification=classification),
            impl.capabilities(),
            text_size=getattr(impl, "text_size", None),
            unread=unread.get(actor.binding.id),
        )
        # The row stays locked until it is sent: a second tap waits and finds it noted.
        handle = await impl.deliver(shown, external_id=external_id)
        raw = (approval.payload or {}).get("channel_handles")
        handles = raw if isinstance(raw, dict) else {}
        # What is closed later is the newer message: the older one's buttons do nothing.
        here = {**(handles.get(channel) or {}), external_id: handle or ""}
        await merge_pending_payload(
            db,
            tenant_id=tenant_id,
            approval_id=approval_id,
            merge={"channel_handles": {**handles, channel: here}},
        )
        await db.commit()
    except Exception:
        await db.rollback()
        logger.warning("could not show approval %s again", approval_id, exc_info=True)


async def bind_from_free_text(
    db: AsyncSession, impl: Any, *, tenant_id: uuid.UUID, channel: str, text: ChannelFreeText
) -> bool:
    """A free-text message to the bot: authorize the sender, then post it
    into their shared ChatSession with the tenant's Assistant agent. Returns whether the
    sender may talk to Oscar from there, whatever becomes of the words.

    Silent for an account with no binding row at all. Before this door existed,
    unrecognised text parsed to `None` and `process_inbound` dropped it without
    a word ("Somebody typing at the bot... Normal, and not an error"), so a
    Telegram account with zero relationship to the tenant got no response
    whatsoever. Replying `REFUSED` to any account that finds the bot's address
    made it an unauthenticated outbound-message amplifier -- anybody could make
    it send messages, and could keep doing it.

    The non-oracle property is untouched: a sender who KNOWS a chat is bound
    still cannot tell "linked but lacks copilot:use" from "linked and
    refused" from "revoked", because all of those still get the identical
    `REFUSED` sentence. What changes is only that a total stranger is not
    answered at all.

    A voice message (`text.audio_ref`) is authorized exactly like typed text
    and then only queued (`oc8.channels.voice_job`): the webhook and the
    poller never download or transcribe. The job goes on through
    `continue_free_text` with the transcript. A channel without
    `fetch_audio` cannot be asked for the audio, so its voice messages are
    ignored.
    """
    if text.audio_ref is not None and getattr(impl, "fetch_audio", None) is None:
        if not text.text.strip():
            logger.info("ignoring a voice message on %s: the channel cannot fetch audio", channel)
            return False
        text = replace(text, audio_ref=None)
    member = await authorized_member(
        db, impl, tenant_id=tenant_id, channel=channel, external_id=text.external_id
    )
    if member is None:
        return False
    if text.audio_ref is not None:
        from oc8.channels.voice_job import NOT_QUEUED, enqueue_channel_voice

        try:
            await enqueue_channel_voice(
                tenant_id=tenant_id,
                channel=channel,
                external_id=text.external_id,
                external_message_id=text.external_message_id,
                ref=text.audio_ref,
            )
        except Exception as exc:
            # Said, not raised: a poll batch that raised would be handled again.
            logger.warning("could not queue a voice message on %s: %s", channel, type(exc).__name__)
            await tell_sender(impl, text.external_id, NOT_QUEUED)
        return True
    await continue_free_text(
        db, impl, tenant_id=tenant_id, channel=channel, member=member, text=text
    )
    return True


async def authorized_member(
    db: AsyncSession,
    impl: Any,
    *,
    tenant_id: uuid.UUID,
    channel: str,
    external_id: str,
    quiet: bool = False,
) -> m.OrgMember | None:
    """The linked member who may talk to the Assistant from this account
    (`off_request_rights`), or None -- after telling a once-linked sender
    `REFUSED`, and telling a total stranger nothing (`bind_from_free_text`'s
    docstring says why). `quiet` tells nobody anything: a check repeated
    later in the same exchange."""
    bound = await binding.resolve(db, tenant_id=tenant_id, channel=channel, external_id=external_id)
    if bound is None or bound.member_id is None:
        if not await binding.has_ever_been_bound(
            db, tenant_id=tenant_id, channel=channel, external_id=external_id
        ):
            logger.info(
                "dropping free text on %s from an account with no binding in tenant %s",
                channel,
                tenant_id,
            )
            return None
        if not quiet:
            await tell_sender(impl, external_id, REFUSED)
        return None
    member = await db.get(m.OrgMember, bound.member_id)
    if (
        member is None
        or member.deleted_at is not None
        or not (await off_request_rights(db, member)).may_chat
    ):
        if not quiet:
            await tell_sender(impl, external_id, REFUSED)
        return None
    return member


async def continue_free_text(
    db: AsyncSession,
    impl: Any,
    *,
    tenant_id: uuid.UUID,
    channel: str,
    member: m.OrgMember,
    text: ChannelFreeText,
) -> None:
    """An authorized member's words -- typed, or a voice message's transcript
    -- into their main conversation (`chat.main`), whichever chat they were in
    last: the parked question they answer, the running turn they steer, else a
    new turn with the tenant Assistant. A question or a running answer that
    came to them on this channel from an older chat is answered there."""
    from oc8.agent.assistant import get_or_create_assistant
    from oc8.chat.main import MemberGone, get_or_create_main_session
    from oc8.chat.service import _SECRET_REFUSAL, send_message

    assistant = await get_or_create_assistant(db, tenant_id=tenant_id)
    try:
        session = await get_or_create_main_session(
            db, tenant_id=tenant_id, member_id=member.id, assistant_id=assistant.id
        )
    except MemberGone:
        await db.rollback()
        await tell_sender(impl, text.external_id, REFUSED)
        return
    if await _answer_parked_question(
        db, impl, main=session, channel=channel, member=member, text=text
    ):
        return
    if await _steer_running_turn(
        db, impl, session=session, channel=channel, member=member, text=text
    ):
        return
    try:
        _msg, run = await send_message(
            db,
            session=session,
            tenant_id=tenant_id,
            message=text.text,
            # Nobody acts for a messenger turn, but it is this member's: only
            # they may steer and stop it, here and in the web chat, and it
            # reads what they may read.
            originating_operator=None,
            messenger_member=member,
            chat_channel=channel,
            chat_channel_external_id=text.external_id,
        )
    except TenantInactive:
        # No run will answer this turn, so it is not kept in the transcript
        # either: roll back what send_message wrote before the intake refused.
        await db.rollback()
        logger.info("free text on %s skipped: organisation %s is not active", channel, tenant_id)
        return
    # send_message() committed via enqueue_run -- re-fetch nothing further needed here.
    if run is None:
        # The Assistant's secret-blindness gate refused this message outright
        # (see send_message's docstring): no run was ever enqueued, so
        # executor.py's terminal-state hook -- the only other place this door
        # sends a Telegram reply -- will never fire for it. Without this
        # branch the sender is told "Bin dran..." and then simply never
        # hears anything again, even though the refusal WAS correctly
        # written to the chat transcript.
        await tell_sender(impl, text.external_id, _SECRET_REFUSAL)
        return
    await tell_sender_gated(impl, text.external_id, "Bin dran, melde mich gleich.")


#: Sent when a message went to the sender's running answer (Ruling 52's
#: "Goes to the running answer", on a messenger).
_STEERED = "Got it, this goes to the running answer."
#: The same for an answer that was asked for in oc8, where it appears.
_STEERED_IN_OC8 = (
    "Got it, this goes to the answer that is running in oc8. You will read it there: {link}"
)
#: Sent when a stop word stopped a run of the sender's, with which it was. The words it
#: answers are repeated to them only where they wrote them.
_STOPPED_ANSWER = "Stopped: the running answer{to}."
_STOPPED_WAITING = "Stopped: the work{to} that was waiting for an approval."
_STOPPED_QUESTION = "Stopped: the answer{to} that was waiting for your reply."
_STOPPED_FOLLOW_UP = "Stopped: the follow-up that was at work."
#: How much of their words is repeated.
_WORDS_REPEATED: Final = 80
#: Sent when the running answer's runtime takes no messages: it can only be
#: stopped, and a second run beside it would answer the same chat twice.
_NOT_STEERABLE = (
    "Your message was not kept: the running answer takes no messages. Please send it again when "
    'that answer is there, or write "stop" to cancel it.'
)

#: Sent when the running answer was asked for in oc8 with a role from sign-in.
_ANSWERING_IN_OC8 = (
    "Your message was not kept: an answer is still running in oc8, and it takes no messages "
    'from here. Please send it again when that answer is there, or write "stop" to cancel it.'
)

#: Sent when the running answer already holds the most messages it may.
_TOO_MANY_WAITING = (
    'Too many messages are already waiting for the running answer. Wait a moment or write "stop".'
)

#: Sent when the text is longer than a running answer takes.
_TOO_LONG = "Your message is too long for the running answer (at most 4,000 characters)."
#: Any other refusal of a message to the running answer.
_NOT_TAKEN = "I could not pass that to the running answer. Please try again."


def _input_refusal(exc: Any) -> str:
    """What the sender is told when `add_run_input` refuses (`InputRefused.code`):
    in German, like the rest of this door -- except the secret gate's own
    sentence, which is the same at every door."""
    from oc8.runtime.clarification import SECRET_REFUSAL

    return {
        "too_many": _TOO_MANY_WAITING,
        "too_long": _TOO_LONG,
        "secret": SECRET_REFUSAL,
    }.get(exc.code, _NOT_TAKEN)


#: States a run is still writing its answer in. A run parked on a question
#: (`waiting_for_input`) is not: the question door answers it, and anything
#: else the sender writes starts a new turn. Nor is one that waits for an
#: approval, maybe for days: it goes on as it is once that is decided.
_STEERABLE_STATES = ("queued", "running")


async def _steer_running_turn(
    db: AsyncSession,
    impl: Any,
    *,
    session: m.ChatSession,
    channel: str,
    member: m.OrgMember,
    text: ChannelFreeText,
) -> bool:
    """Free text while the sender's previous turn is still being answered goes
    to THAT run (Ruling 52, as in the web composer); a stop word stops it.

    `session` is their main conversation, looked at first. Then the run that
    asked: one in an older chat of theirs that came to them on this channel, and
    for other words than a stop word only when it answers what they wrote on a
    messenger. Words go into a run that is at it alone, never into a follow-up,
    which answers nothing, nor into one that waits for an approval: beside those
    they are a turn of their own. A stop word stops those too, once nothing is
    being answered.

    Only the sender's own run (Ruling 58: the same "whose run" rule as Live,
    watch and the web's steer, `whose_run`); one that somebody else wrote into
    takes the stop word only, parked on a question too: it is their way out
    (R63). Returns True when the message was consumed; False lets it start a
    new turn (nothing is running, or the run is somebody else's)."""
    stops = text.text.strip().lower() in _ESCAPE_WORDS
    async for run in _unfinished(db, session, channel=channel, stops=stops):
        if await _goes_to_run(
            db, impl, run=run, channel=channel, member=member, text=text, stops=stops
        ):
            return True
    return False


async def _unfinished(
    db: AsyncSession, main: m.ChatSession, *, channel: str, stops: bool
) -> AsyncIterator[m.AgentRun]:
    """The runs a message may go to, in the order they are tried: what is being answered in
    `main`, then in another chat of its member that is told on `channel`. For a stop word
    also what is not being answered, last: follow-ups at work, then what waits."""
    from oc8.copilot.door import door_of

    def rank(run: m.AgentRun) -> int:
        if run.state in _STEERABLE_STATES:
            return 0 if door_of(run.context) != "followup" else 1
        return 2 if run.state == "waiting_for_approval" else 3

    session_id = m.AgentRun.context["chat_session_id"].astext
    states = (*_STEERABLE_STATES, *(("waiting_for_approval", "waiting_for_input") if stops else ()))
    unfinished = (
        select(m.AgentRun)
        .where(
            m.AgentRun.tenant_id == main.tenant_id,
            m.AgentRun.source == "chat",
            m.AgentRun.state.in_(states),
        )
        .order_by(m.AgentRun.created_at.desc())
    )
    here = list(await db.scalars(unfinished.where(session_id == str(main.id))))
    for run in here:
        if rank(run) == 0:
            yield run
    others = select(cast(m.ChatSession.id, String)).where(
        m.ChatSession.tenant_id == main.tenant_id,
        m.ChatSession.member_id == main.member_id,
        m.ChatSession.id != main.id,
    )
    elsewhere = await db.scalars(
        unfinished.where(
            m.AgentRun.context["chat_channel"].astext == channel, session_id.in_(others)
        )
    )
    rest = [run for run in here if rank(run) > 0]
    rest += [run for run in elsewhere if stops or door_of(run.context) == "messenger"]
    for run in sorted(rest, key=rank):
        if stops or rank(run) == 0:
            yield run


def _what_stops(run: m.AgentRun, channel: str) -> str:
    """What the sender is told that a stop word stopped."""
    from oc8.copilot.door import door_of
    from oc8.runtime.fencing import one_line

    context = run.context or {}
    if door_of(context) == "followup":
        return _STOPPED_FOLLOW_UP
    wrote = ""
    if context.get("chat_channel") == channel and context.get("turn_role") == "user":
        wrote = one_line(str(context.get("turn_message") or ""), _WORDS_REPEATED)
    said = {"waiting_for_approval": _STOPPED_WAITING, "waiting_for_input": _STOPPED_QUESTION}
    return said.get(run.state, _STOPPED_ANSWER).format(to=f" to “{wrote}”" if wrote else "")


async def _goes_to_run(
    db: AsyncSession,
    impl: Any,
    *,
    run: m.AgentRun,
    channel: str,
    member: m.OrgMember,
    text: ChannelFreeText,
    stops: bool,
) -> bool:
    """`_steer_running_turn` for one run."""
    from oc8.channels.replies import link_to_chat
    from oc8.connections.causal import goes_on_with_a_sign_in_role
    from oc8.runtime.person import whose_run
    from oc8.runtime.run_inputs import (
        InputRefused,
        add_run_input,
        request_stop,
        run_accepts_inputs,
    )

    tenant_id = run.tenant_id
    whose = await whose_run(db, run)
    if not whose.is_own(member.id):
        return False
    if run.state == "waiting_for_input" and whose.is_steered_by(member.id):
        return False  # their own parked question: a new turn, as before
    if stops:
        said = _what_stops(run, channel)
        await request_stop(db, run=run, actor_member_id=member.id, principal=None, door=channel)
        await db.commit()
        await tell_sender_gated(impl, text.external_id, said)
        return True
    if not whose.is_steered_by(member.id):
        return False
    if member.role_id is None and await goes_on_with_a_sign_in_role(db, run):
        # It would act on their words with a role that may be gone since, and that never
        # counts here.
        await tell_sender_gated(impl, text.external_id, _ANSWERING_IN_OC8)
        return True
    if not await run_accepts_inputs(db, run):
        await tell_sender_gated(impl, text.external_id, _NOT_STEERABLE)
        return True
    try:
        await add_run_input(db, run=run, member=member, text=text.text, from_messenger=True)
    except InputRefused as exc:
        if exc.code == "finished":
            # The run ended before the text got to it: it is a new turn after
            # all. Nothing was written, but this transaction holds the
            # tenant's audit and the run's input locks (`lock_run_inputs`):
            # end it before the new turn, so `send_message` starts from a
            # fresh one, and bind the tenant again for it. Commit, not
            # rollback: whatever came before (nothing but reads today) stays,
            # and loaded rows stay usable.
            await db.commit()
            await db.execute(
                sql_text("SELECT set_config('app.tenant_id', :tid, true)"),
                {"tid": str(tenant_id)},
            )
            return False
        # Refused before anything was written; said in German, and the
        # secret gate's own sentence as is, ungated, like the secret refusal
        # of a new turn.
        await tell_sender(impl, text.external_id, _input_refusal(exc))
        return True
    here = (run.context or {}).get("chat_channel") == channel
    said = _STEERED if here else _STEERED_IN_OC8.format(link=link_to_chat(run))
    await db.commit()
    await tell_sender_gated(impl, text.external_id, said)
    return True


#: Sent once a messenger reply has answered a parked question. German, like
#: the door's other acknowledgement ("Bin dran, melde mich gleich.").
_ANSWER_TAKEN = "Danke, ich mache weiter."

#: A reply that means "not an answer -- let me say something else". It starts
#: an ordinary turn; the question stays open in oc8.
_ESCAPE_WORDS = frozenset({"abbrechen", "abbruch", "cancel", "stop", "/cancel", "/abbrechen"})


async def _answer_parked_question(
    db: AsyncSession,
    impl: Any,
    *,
    main: m.ChatSession,
    channel: str,
    member: m.OrgMember,
    text: ChannelFreeText,
) -> bool:
    """A reply to the numbered questions a chat run parked on (spec §4.1).

    Only a STRUCTURED question sent to this channel is answered here -- that is
    the one the sender was handed numbered options for (`executor.py`). A plain
    question keeps its old door (the sender was told to answer in oc8), so free
    text then starts a new turn as before. Only runs in the sender's OWN chat
    sessions qualify, `main`, their main conversation, before any other, and
    only for a turn they wrote (`person.may_answer_its_question`).

    Returns True when the message was consumed (answered, or refused with the
    questions repeated), False to let it start a new turn.
    """
    from oc8.chat.questions import QuestionError, format_for_messenger, questions_from_json

    if text.text.strip().lower() in _ESCAPE_WORDS:
        return False
    from oc8.channels.replies import classification_of
    from oc8.chat.service import QuestionNotAnswerable, answer_parked_question
    from oc8.data_rights.results import asked_of_another
    from oc8.runtime.clarification import AnswerRefused
    from oc8.runtime.person import may_answer_its_question

    tenant_id = main.tenant_id
    own_sessions = [
        str(sid)
        for sid in (
            await db.execute(
                select(m.ChatSession.id).where(
                    m.ChatSession.tenant_id == tenant_id, m.ChatSession.member_id == member.id
                )
            )
        ).scalars()
    ]
    run = (
        await db.execute(
            select(m.AgentRun)
            .where(
                m.AgentRun.tenant_id == tenant_id,
                m.AgentRun.source == "chat",
                m.AgentRun.state == "waiting_for_input",
                m.AgentRun.context["chat_channel"].astext == channel,
                m.AgentRun.context.has_key("pending_questions"),
                m.AgentRun.context["chat_session_id"].astext.in_(own_sessions),
            )
            .order_by(
                m.AgentRun.context["chat_session_id"].astext != str(main.id),
                m.AgentRun.created_at.desc(),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if run is None or not may_answer_its_question(run.context, member):
        return False
    if await asked_of_another(db, run.id, member.id):
        return False
    classification = await classification_of(db, run)
    if not may_carry(impl, classification):
        # The numbered questions were withheld on this channel (`_tell_channel`
        # sends a hint instead), so the sender never saw what a "1,3" would
        # pick: nothing here can be an answer to them.
        return False
    session = await db.get(m.ChatSession, uuid.UUID(str(run.context["chat_session_id"])))
    clarification = (
        await db.execute(
            select(m.Clarification)
            .where(m.Clarification.run_id == run.id, m.Clarification.status == "open")
            .order_by(m.Clarification.created_at.desc())
            .limit(1)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if session is None or clarification is None:
        return False
    questions = questions_from_json(run.context["pending_questions"])
    try:
        await answer_parked_question(
            db,
            session=session,
            run=run,
            clarification=clarification,
            text=text.text,
            answers=None,
            member=member,
            via=channel,
            principal=None,
        )
    except AnswerRefused as exc:
        # The secret gate every answer door shares: nothing was written, the
        # question stays open. The sender is told why.
        await tell_sender(impl, text.external_id, str(exc))
        return True
    except QuestionNotAnswerable:
        # Raised before anything changed, and without a rollback: that would end
        # the transaction-local tenant binding the new turn below still needs.
        return False
    except QuestionError as exc:
        await db.rollback()
        await tell_sender_gated(
            impl, text.external_id, f"{exc}\n\n{format_for_messenger(questions)}", classification
        )
        return True
    run_id = run.id
    await db.commit()
    # Published only after the commit: a stream entry whose run row is not yet
    # visible is a run a worker picks up and cannot find.
    from oc8.runtime.intake import publish_run

    await publish_run(run_id=run_id, tenant_id=tenant_id)
    await tell_sender(impl, text.external_id, _ANSWER_TAKEN)
    return True


#: How long a group is not told again where to write.
_POINT_AGAIN_S: Final = 3600
#: The channels whose capa was warned of in this process.
_NEVER_SAID: set[str] = set()


async def _point_to_direct_chat(
    impl: Any, tenant_id: uuid.UUID, channel: str, update: dict[str, Any]
) -> None:
    """A code is not looked at here, so it stays good, and nothing says whether it was."""
    logger.info("a message on %s was not sent in a direct chat and is left", channel)
    asked_in = getattr(impl, "asked_in", None)
    point = getattr(impl, "point_to_direct_chat", None)
    if asked_in is None or point is None:
        return
    try:
        group = asked_in(update)
        if group and await _not_told_lately(tenant_id, channel, group):
            await point(update)
    except Exception as exc:
        logger.warning("could not answer on %s: %s", channel, type(exc).__name__)


async def _not_told_lately(tenant_id: uuid.UUID, channel: str, group: str) -> bool:
    """Raises without Redis: rather no answer than one to every message."""
    # Hashed: the platform's own name of the group, of any length.
    digest = hashlib.sha256(group.encode()).hexdigest()
    client = job_record.redis_client()
    try:
        key = f"oc8:{tenant_id}:channel-pointed:{channel}:{digest}"
        return bool(await client.set(key, "1", nx=True, ex=_POINT_AGAIN_S))
    finally:
        await client.aclose()


def _warn_of_silent_capa(channel: str) -> None:
    from oc8.capas.contributions import contributors_of_channel

    if channel in _NEVER_SAID:
        return
    _NEVER_SAID.add(channel)
    logger.warning(
        "capa %s (channel %s) does not set `direct` on what its parse_inbound returns, so all "
        "its messages are refused; see docs/developer/plugin-types.md",
        ", ".join(contributors_of_channel(channel)) or "unknown",
        channel,
    )


async def process_inbound(
    db: AsyncSession,
    impl: ApprovalChannel,
    *,
    tenant_id: uuid.UUID,
    channel: str,
    update: dict[str, Any],
) -> None:
    """One raw platform update, parsed and routed. The single entrypoint both
    the inbound webhook (`api/v1/channels.py`) and the poll loop
    (`oc8.channels.poll`) call, so a platform update is handled identically
    regardless of how it arrived."""
    parsed = impl.parse_inbound(update)
    if parsed is None:
        # Somebody typing at the bot, a delivery receipt, the platform's own
        # housekeeping. Normal, and not an error.
        return
    if parsed.direct is None:
        _warn_of_silent_capa(channel)
        return
    if not parsed.direct:
        await _point_to_direct_chat(impl, tenant_id, channel, update)
        return
    now = dt.datetime.now(dt.UTC)
    accepted = False
    if isinstance(parsed, ChannelLink):
        accepted = await bind_from_link(db, impl, tenant_id=tenant_id, channel=channel, link=parsed)
    elif isinstance(parsed, ChannelDecision):
        accepted = await apply_decision(
            db, impl, tenant_id=tenant_id, channel=channel, decision=parsed
        )
    elif isinstance(parsed, ChannelFreeText):
        accepted = await bind_from_free_text(
            db, impl, tenant_id=tenant_id, channel=channel, text=parsed
        )
    if accepted:
        await _note_use(
            db, tenant_id=tenant_id, channel=channel, external_id=parsed.external_id, at=now
        )


async def _note_use(
    db: AsyncSession, *, tenant_id: uuid.UUID, channel: str, external_id: str, at: dt.datetime
) -> None:
    """After the sender was answered, and in a transaction of its own: no message is slower
    for it, and none is lost with it -- raising would have the platform send it again."""
    await db.commit()
    try:
        await db.execute(
            sql_text("SELECT set_config('app.tenant_id', :tid, true)"), {"tid": str(tenant_id)}
        )
        await binding.note_use(
            db, tenant_id=tenant_id, channel=channel, external_id=external_id, at=at
        )
        await db.commit()
    except Exception:
        logger.warning("could not note the use of a link on %s", channel, exc_info=True)
        await db.rollback()
