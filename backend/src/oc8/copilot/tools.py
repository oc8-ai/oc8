"""The Copilot's dot tools (design §7a.3-§7a.4). Every call resolves the
member behind the run's task and scopes everything to them; a model naming
another member's responsibility gets "not found"."""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from typing import Any, Literal
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agent.control_tools import (
    CANCEL_FOLLOWUP,
    COPILOT_TOOL_NAMES,
    COPILOT_TOOLS,
    RESPONSIBILITY_CLOSE,
    RESPONSIBILITY_OPEN,
    RESPONSIBILITY_UPDATE,
    SCHEDULE_FOLLOWUP,
    ControlOutcome,
    _resolve_agent_actor,
)
from oc8.copilot.door import door_of
from oc8.copilot.followups import cancel_followup, list_followups, schedule_followup
from oc8.copilot.responsibilities import (
    ResponsibilityError,
    close_responsibility,
    get_owned,
    open_responsibility,
    update_responsibility,
)
from oc8.copilot.schedule import FollowupRejected, validate_followup
from oc8.data_rights.pins import told_by_responsibility, words_restricted
from oc8.data_rights.touched import runs_mark, take_over
from oc8.ids import uuid_or_none
from oc8.modelrouter import ToolCall
from oc8.realtime.emit import publish_copilot_changed
from oc8.triggers.zones import zone_for_member

logger = logging.getLogger(__name__)

__all__ = ["COPILOT_TOOLS", "execute_copilot_tool", "uuid_or_none"]


class _BadArgument(ValueError):
    """A tool argument of the wrong type; becomes an ERROR string, never a raise."""


def _text(args: dict[str, Any], key: str, *, required: bool = False) -> str | None:
    raw = args.get(key)
    if raw is None:
        if required:
            raise _BadArgument(f"{key} is required")
        return None
    if not isinstance(raw, str):
        raise _BadArgument(f"{key} must be a string")
    return raw


def _flag(args: dict[str, Any], key: str) -> bool:
    raw = args.get(key)
    if raw is None:
        return False
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str) and raw.strip().lower() in ("true", "false"):
        return raw.strip().lower() == "true"
    raise _BadArgument(f"{key} must be true or false")


def _channel(context: dict[str, Any]) -> str | None:
    raw = context.get("chat_channel")
    return str(raw) if raw else None


def _card(r: m.Responsibility) -> dict[str, Any]:
    return {
        "component_key": "responsibility_card",
        "props": {
            "id": str(r.id),
            "title": r.title,
            "goal": r.goal,
            "state": r.state,
            "nextStep": r.next_step,
        },
    }


async def execute_copilot_tool(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    agent: m.Agent,
    task: m.Task,
    tc: ToolCall,
    run_id: uuid.UUID | None,
) -> ControlOutcome | None:
    """Run one dot tool, or return None for a name this module does not own."""
    if tc.name not in COPILOT_TOOL_NAMES:
        return None
    if not agent.is_tenant_assistant:
        return ControlOutcome(output="ERROR: only Oscar keeps responsibilities")
    # Same seam as the other Copilot write tools: None when nobody is behind the
    # task, or when the run was posted by someone other than the session's own
    # member (a colleague's reply from before Oscar chats were private). Their dots must never be
    # created as -- and later fire with the authority of -- the colleague.
    actor = await _resolve_agent_actor(db, tenant_id=tenant_id, task=task, run_id=run_id)
    if actor is None:
        return ControlOutcome(
            output="ERROR: only the person this conversation belongs to can set up "
            "their responsibilities"
        )
    member = actor.member
    args = tc.arguments if isinstance(tc.arguments, dict) else {}
    run = await db.get(m.AgentRun, run_id) if run_id else None
    context: dict[str, Any] = (run.context or {}) if run is not None else {}
    door = door_of(context)
    try:
        outcome = await _dispatch(
            db,
            tenant_id=tenant_id,
            agent=agent,
            member=member,
            tc=tc,
            args=args,
            context=context,
            door=door,
            run_id=run_id,
        )
        if not outcome.output.startswith("ERROR"):
            await _announce(tenant_id, member.id, tc.name)
        return outcome
    except _BadArgument as exc:
        return ControlOutcome(output=f"ERROR: {exc}")
    except (ResponsibilityError, FollowupRejected) as exc:
        return ControlOutcome(output=f"ERROR: {exc}")


async def _announce(tenant_id: uuid.UUID, member_id: uuid.UUID, tool_name: str) -> None:
    """Tell the member's open tabs a dot changed. Best effort: the run commits
    later, and the frontend refetches responsibilities and follow-ups on every
    run.status event as well (lib/live/apply-event.ts)."""
    is_followup = tool_name in (SCHEDULE_FOLLOWUP.name, CANCEL_FOLLOWUP.name)
    kind = "followup" if is_followup else "responsibility"
    try:
        await publish_copilot_changed(tenant_id, member_id=member_id, kind=kind)
    except Exception:
        logger.warning("could not publish copilot.%s for member %s", kind, member_id)


async def _dispatch(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    agent: m.Agent,
    member: m.OrgMember,
    tc: ToolCall,
    args: dict[str, Any],
    context: dict[str, Any],
    door: str,
    run_id: uuid.UUID | None,
) -> ControlOutcome:
    own: uuid.UUID | None = None
    if door == "followup":
        # A follow-up turn may only touch the responsibility that fired it.
        fu = context.get("followup")
        own = uuid_or_none(fu.get("responsibility_id")) if isinstance(fu, dict) else None
        if own is None:
            return ControlOutcome(output="ERROR: this follow-up has no responsibility to act on")
    if tc.name == RESPONSIBILITY_OPEN.name:
        if door == "followup":
            return ControlOutcome(
                output="ERROR: a follow-up cannot start new responsibilities; ask the person"
            )
        session_id = uuid_or_none(context.get("chat_session_id"))
        if session_id is None:
            return ControlOutcome(output="ERROR: responsibilities start in a conversation")
        r = await open_responsibility(
            db,
            tenant_id=tenant_id,
            member_id=member.id,
            chat_session_id=session_id,
            title=_text(args, "title", required=True) or "",
            goal=_text(args, "goal", required=True) or "",
            notify_rule=_text(args, "notify_rule") or "risks_and_decisions",
            origin_channel=(_channel(context) if door == "messenger" else None),
            run_id=run_id,
            actor_agent_id=agent.id,
            member_subject=member.subject,
        )
        return ControlOutcome(
            output=f"Responsibility opened ({r.id}).", rendered_component=_card(r)
        )
    if tc.name == CANCEL_FOLLOWUP.name:
        fid = uuid_or_none(args.get("followup_id"))
        if door == "followup":
            mine = {
                t.id
                for t in await list_followups(db, tenant_id=tenant_id, member_id=member.id)
                if t.responsibility_id == own
            }
            if fid is not None and fid not in mine:
                return ControlOutcome(output="ERROR: a follow-up can only end its own follow-ups")
        if fid is None or not await cancel_followup(
            db, tenant_id=tenant_id, member_id=member.id, trigger_id=fid
        ):
            return ControlOutcome(output="ERROR: follow-up not found")
        return ControlOutcome(output="Follow-up ended.")
    rid = uuid_or_none(args.get("responsibility_id"))
    if rid is None:
        return ControlOutcome(output="ERROR: responsibility_id is required")
    if door == "followup" and tc.name != SCHEDULE_FOLLOWUP.name and rid != own:
        return ControlOutcome(output="ERROR: a follow-up can only change its own responsibility")
    shown = await get_owned(db, tenant_id=tenant_id, member_id=member.id, responsibility_id=rid)
    if shown is not None and run_id is not None:
        # Before it is written over: the answer, its card or the follow-up's text say words
        # that a turn of another chat may have written.
        told = await told_by_responsibility(db, shown)
        mark = await runs_mark(db, told.runs - {run_id})
        await take_over(
            db,
            await db.get_one(m.AgentRun, run_id),
            mark.entries | told.entries,
            readers=mark.readers,
        )
    if tc.name == RESPONSIBILITY_UPDATE.name:
        state = _text(args, "state")
        if state is not None and state not in ("active", "paused"):
            return ControlOutcome(output="ERROR: state must be active or paused")
        withheld = False
        if args.get("next_step") is None and shown is not None and shown.next_step:
            wrote = [(shown.next_step_run_id, shown.updated_at)]
            withheld = await words_restricted(db, shown, wrote, chat=shown.chat_session_id)
        r = await update_responsibility(
            db,
            tenant_id=tenant_id,
            member_id=member.id,
            responsibility_id=rid,
            next_step=_text(args, "next_step"),
            state=state,
            report=_flag(args, "report"),
            run_id=run_id,
        )
        if withheld:
            # An earlier turn's words, which this one's model may not be allowed to see.
            return ControlOutcome(output="Updated. The next step is as it was.")
        return ControlOutcome(output=f"Updated. Next step: {r.next_step or '-'}")
    if tc.name == RESPONSIBILITY_CLOSE.name:
        close_state = _text(args, "state")
        if close_state == "done":
            final: Literal["done", "cancelled"] = "done"
        elif close_state == "cancelled":
            final = "cancelled"
        else:
            return ControlOutcome(output="ERROR: state must be done or cancelled")
        r = await close_responsibility(
            db,
            tenant_id=tenant_id,
            member_id=member.id,
            responsibility_id=rid,
            state=final,
            reason=_text(args, "reason") or "",
            actor_agent_id=agent.id,
            member_subject=member.subject,
        )
        return ControlOutcome(output=f"Responsibility {final}.", rendered_component=_card(r))
    if tc.name != SCHEDULE_FOLLOWUP.name:
        return ControlOutcome(output="ERROR: unknown tool")
    kind = _text(args, "kind", required=True) or ""
    if door == "followup":
        # A follow-up turn reads content the person may not have written (a
        # mail, a page). It must not be able to persist a recurring instruction
        # from it: only a single re-check of the SAME responsibility, and only
        # when nothing else is already scheduled for it.
        fu = context.get("followup")
        firing = uuid_or_none(fu.get("trigger_id")) if isinstance(fu, dict) else None
        if kind != "once":
            return ControlOutcome(
                output="ERROR: a follow-up can only schedule one more single check; "
                "recurring follow-ups are set up in a conversation with the person"
            )
        if own != rid:
            return ControlOutcome(
                output="ERROR: a follow-up can only reschedule its own responsibility"
            )
        others = [
            t
            for t in await list_followups(db, tenant_id=tenant_id, member_id=member.id)
            if t.responsibility_id == rid and t.enabled and t.id != firing
        ]
        if others:
            return ControlOutcome(
                output="ERROR: this responsibility already has another follow-up scheduled"
            )
    prompt = _text(args, "prompt") or ""
    theirs = await zone_for_member(db, tenant_id=tenant_id, member_id=member.id)
    spec = validate_followup(
        kind=kind,
        timezone=_text(args, "timezone") or theirs.key,
        run_at=_text(args, "run_at"),
        cron_expression=_text(args, "cron_expression"),
        ends_at=_text(args, "ends_at"),
        now=dt.datetime.now(tz=dt.UTC),
    )
    t = await schedule_followup(
        db,
        tenant_id=tenant_id,
        member_id=member.id,
        responsibility_id=rid,
        assistant_id=agent.id,
        spec=spec,
        prompt=prompt,
        member_subject=member.subject,
        run_id=run_id,
    )
    owned = await get_owned(db, tenant_id=tenant_id, member_id=member.id, responsibility_id=rid)
    # The next fire in the trigger's own zone, so "09:00" reads as 09:00.
    when = t.next_run_at.astimezone(ZoneInfo(spec.timezone)).isoformat() if t.next_run_at else None
    return ControlOutcome(
        output=f"Follow-up saved ({t.id}); next at {when} ({spec.timezone}).",
        rendered_component={
            "component_key": "followup_card",
            "props": {
                "id": str(t.id),
                "responsibilityTitle": owned.title if owned else "",
                "kind": t.kind,
                "when": when,
                "timezone": t.timezone,
                "endsAt": t.ends_at.isoformat() if t.ends_at else None,
            },
        },
    )
