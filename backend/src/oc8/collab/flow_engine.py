"""Thin flow engine: start a run, fire its stages, settle them by outcome.
It creates handoffs (and, through registered firers, agent runs and approval
cards) and tracks state — all work happens in the target departments through
their own agents/permissions (invariant I3, §14a.4)."""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Awaitable, Callable, Collection, Mapping
from typing import TYPE_CHECKING, Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.collab.contracts import apply_payload_map
from oc8.collab.flow_context import (
    FLOW_ASKER_KEY,
    FLOW_WITHHELD_KEY,
    HISTORY_KEY,
    REPEAT_KEY,
    STARTER_TOKEN_ROLE_KEY,
    read_path,
    replace_stage,
    round_of,
    set_stage,
    stage_state,
)
from oc8.collab.flow_spec import (
    CONDITION_OPS,
    OUTCOMES,
    FlowSpec,
    Stage,
    downstream_of,
    parse_flow_spec,
    round_set,
)
from oc8.collab.handoff import HandoffError, PayloadInvalid, create_handoff, reject_handoff
from oc8.data_rights.asker import ASKER_KEY, asker_after_words, asker_stamp, flow_run_asker
from oc8.data_rights.touched import (
    FLOW_AREAS_KEY,
    with_colleagues_words,
    with_private_words,
)

if TYPE_CHECKING:
    from oc8.auth.principal import Principal

# Flow-created handoffs are attributed to a stable non-agent actor.
FLOW_ACTOR = uuid.UUID("00000000-0000-7000-8000-0000000f0000")
#: The cancellation kind of an agent-stage run stopped because its flow run
#: stopped (cancelled, archived, or failed with nothing handling it).
FLOW_CANCELLED_KIND = "flow_cancelled"
#: The cancellation_kind of a flow stage's run stopped at its time limit.
FLOW_TIMEOUT_KIND = "flow_timeout"

_OPS = CONDITION_OPS


class FlowError(ValueError):
    """A flow engine operation failed."""


def condition_ok(condition: str | None, context: dict[str, Any]) -> bool:
    if not condition:
        return True
    parts = condition.split(maxsplit=2)
    if len(parts) != 3 or parts[1] not in _OPS:
        raise FlowError(f"unsupported condition: {condition!r}")
    left = read_path(context, parts[0])
    raw = parts[2]
    try:
        right: Any = float(raw)
        left = float(left) if left is not None else None
    except ValueError:
        right = raw.strip("'\"")
    if left is None:
        return False
    return bool(_OPS[parts[1]](left, right))


#: Stage statuses that mean the stage has fired and has not ended yet.
OPEN: frozenset[str] = frozenset({"running", "waiting"})
#: Stage statuses that are final; each is also the outcome the stage emits.
SETTLED: frozenset[str] = frozenset().union(*OUTCOMES.values()) | {"failed"}

Firer = Callable[[AsyncSession, m.FlowRun, FlowSpec, Stage], Awaitable[None]]


async def fire_handoff_stage(
    db: AsyncSession, run: m.FlowRun, spec: FlowSpec, stage: Stage
) -> None:
    if stage.handoff is None:
        raise FlowError(f"stage {stage.id!r} has no handoff")
    ht = (
        await db.execute(select(m.HandoffType).where(m.HandoffType.name == stage.handoff.type))
    ).scalar_one_or_none()
    if ht is None:
        raise FlowError(f"unknown handoff type: {stage.handoff.type}")
    mapped = apply_payload_map(stage.handoff.payload_map, run.context)
    try:
        handoff = await create_handoff(
            db,
            tenant_id=run.tenant_id,
            handoff_type=ht,
            source_department_id=spec.trigger.from_department_id,
            target_department_id=stage.handoff.to_department_id,
            payload=mapped,
            created_by=FLOW_ACTOR,
            gate=stage.handoff.gate,
            flow_run_id=run.id,
        )
    except PayloadInvalid as exc:
        raise FlowError(
            f"The payload does not fit the handoff type '{stage.handoff.type}': {exc}"
        ) from exc
    # Remember which stage a handoff belongs to so its completion advances the
    # flow. Kept under a reserved key so it never collides with mapped payload.
    mapping = dict(run.context.get("__handoff_stage", {}))
    mapping[str(handoff.id)] = stage.id
    run.context = {**run.context, "__handoff_stage": mapping}
    set_stage(run, stage.id, handoff_id=str(handoff.id))


async def _fire_agent_stage(db: AsyncSession, run: m.FlowRun, spec: FlowSpec, stage: Stage) -> None:
    # Imported here: flow_agent_stage records outcomes through this module.
    from oc8.collab.flow_agent_stage import fire_agent_stage

    await fire_agent_stage(db, run, spec, stage)


async def _fire_approval_stage(
    db: AsyncSession, run: m.FlowRun, spec: FlowSpec, stage: Stage
) -> None:
    # Imported here: flow_approval_stage records outcomes through this module.
    from oc8.collab.flow_approval_stage import fire_approval_stage

    await fire_approval_stage(db, run, spec, stage)


async def _fire_for_each_stage(
    db: AsyncSession, run: m.FlowRun, spec: FlowSpec, stage: Stage
) -> None:
    # Imported here: flow_for_each_stage records outcomes through this module.
    from oc8.collab.flow_for_each_stage import fire_for_each_stage

    await fire_for_each_stage(db, run, spec, stage)


#: How each stage kind is fired.
FIRERS: dict[str, Firer] = {
    "handoff": fire_handoff_stage,
    "agent": _fire_agent_stage,
    "approval": _fire_approval_stage,
    "for_each": _fire_for_each_stage,
}
#: Stage kinds that run (agent work) rather than wait for a person or a
#: department once fired.
RUNNING_KINDS: frozenset[str] = frozenset({"agent", "for_each"})


def stages_by_outcome(run: m.FlowRun) -> set[str]:
    """Every `<stage>.<outcome>` the run has emitted so far."""
    stages = (run.context or {}).get("stages") or {}
    return {
        f"{stage_id}.{state.get('status')}"
        for stage_id, state in stages.items()
        if isinstance(state, dict) and state.get("status") in SETTLED
    }


def _status(run: m.FlowRun, stage_id: str) -> str | None:
    return stage_state(run, stage_id).get("status")


def _handled(spec: FlowSpec, emitted: str) -> bool:
    """Whether some stage listens to `<stage>.<outcome>`."""
    return any(emitted in stage.triggers() for stage in spec.stages)


def _reachable(run: m.FlowRun, stage: Stage, emitted: set[str]) -> tuple[bool, bool]:
    """(satisfied, impossible) for a stage's triggers given what was emitted."""
    triggers = stage.triggers()
    if not triggers:
        return True, False
    hit = [t in emitted for t in triggers]
    # A trigger is dead once its source settled with another outcome: a
    # stage settles once, so that outcome can never be emitted any more.
    dead = [t not in emitted and _status(run, t.rpartition(".")[0]) in SETTLED for t in triggers]
    if stage.joins_all():
        return all(hit), any(dead)
    return any(hit), all(dead)


#: The run statuses that end a run on its own: each tells the starter.
FINISHED: frozenset[str] = frozenset({"completed", "failed", "rejected"})


async def end_run(
    db: AsyncSession, run: m.FlowRun, status: str, spec: FlowSpec | None = None
) -> None:
    """End the run with `status`. A run ending on its own (`FINISHED`) tells
    its starter once; `spec`, when known, helps name the stage that ended it."""
    ending = run.status != status
    run.status = status
    run.current_stages = []
    if ending and status not in CANCELLABLE:
        # Once, as it ends: a later write to the row never moves it
        # (`collab.flow_finished` reads it).
        run.finished_at = dt.datetime.now(dt.UTC)
    await db.flush()
    from oc8.realtime.bus import get_event_bus

    await get_event_bus().publish_event(
        run.tenant_id,
        "flow_run.status",
        {"flow_run_id": str(run.id), "status": run.status},
        source=f"oc8/flow_run/{run.id}",
    )
    if ending and status in FINISHED:
        await _notify_finished(db, run, spec)
        # A flow trigger listening on this flow starts once this commits.
        from oc8.collab.flow_finished import fire_after_flow_run_commit

        await fire_after_flow_run_commit(db, run)


def _ending_stage(run: m.FlowRun, spec: FlowSpec | None) -> str | None:
    """The stage whose outcome ended the run as failed or rejected: the
    first one that settled so and that nothing listens to."""
    stages = (run.context or {}).get("stages") or {}
    order = [s.id for s in spec.stages] if spec is not None else list(stages)
    for stage_id in order:
        state = stages.get(stage_id)
        if not isinstance(state, dict) or state.get("status") != run.status:
            continue
        if spec is None or not _handled(spec, f"{stage_id}.{run.status}"):
            return str(stage_id)
    return None


def _finished_reason(
    run: m.FlowRun, spec: FlowSpec | None, *, show_error: bool = True
) -> tuple[str, str] | None:
    """`(en, de)`: why the run ended failed or rejected, naming the stage;
    None for any other status. The failed stage's error only with
    `show_error` (the reader may see that stage's agent's work, and what the
    flow run holds of the data its agents read)."""
    if run.status not in ("failed", "rejected"):
        return None
    stage_id = _ending_stage(run, spec)
    if stage_id is None:
        if run.status == "failed":
            return ("The flow failed.", "Der Flow ist fehlgeschlagen.")
        return ("The flow was rejected.", "Der Flow wurde abgelehnt.")
    if run.status == "rejected":
        return (
            f"Stage '{stage_id}' was rejected.",
            f"Die Stufe '{stage_id}' wurde abgelehnt.",
        )
    error = stage_state(run, stage_id).get("error") if show_error else None
    detail = f": {error}" if error else "."
    return (
        f"Stage '{stage_id}' failed{detail}",
        f"Die Stufe '{stage_id}' ist fehlgeschlagen{detail}",
    )


def _never_ran(run: m.FlowRun, stage_id: str) -> bool:
    """Whether the agent stage failed as its run could not be started: the
    reason is oc8's own words, and quotes nothing an agent read."""
    state = stage_state(run, stage_id)
    return (
        state.get("kind") == "agent"
        and state.get("fired_at") is not None
        and state.get("run_id") is None
    )


async def _starter_sees_stage_work(
    db: AsyncSession, run: m.FlowRun, spec: FlowSpec | None, stage_id: str
) -> bool:
    """May the run's starter see what `stage_id`'s agent did -- its error
    included? The run DTO's rule (`agents_whose_work_is_visible`), held with
    the starter's authority and the token role the start captured. A stage
    that runs no agent says nothing more than its own outcome."""
    from oc8.agents.repo import agents_whose_work_is_visible
    from oc8.authz.authority import authority_for_member, tenant_wide_read
    from oc8.authz.permissions import AGENT, VIEW, perm
    from oc8.authz.scope import scope_for_member

    stage = next((s for s in spec.stages if s.id == stage_id), None) if spec else None
    kind = stage.kind if stage is not None else stage_state(run, stage_id).get("kind")
    if kind not in ("agent", "for_each"):
        return True
    member = await db.get(m.OrgMember, run.started_by) if run.started_by else None
    if member is None:
        return False
    role = (run.context or {}).get(STARTER_TOKEN_ROLE_KEY)
    token_role = role if isinstance(role, str) else None
    authority = await authority_for_member(db, member, token_role=token_role)
    tenant_wide = tenant_wide_read(authority, perm(AGENT, VIEW))
    body = (stage.agent or stage.for_each) if stage is not None else None
    if body is None:
        # No spec to name the agent: the run DTO shows such a stage only to
        # a tenant-wide `agent:view` holder.
        return tenant_wide
    scope = await scope_for_member(db, member, token_role=token_role)
    visible = await agents_whose_work_is_visible(
        db,
        viewable=scope.viewable,
        tenant_wide=tenant_wide,
        member_id=member.id,
        agent_ids=[body.agent_id],
    )
    return body.agent_id in visible


async def _notify_finished(db: AsyncSession, run: m.FlowRun, spec: FlowSpec | None) -> None:
    """The one `flow.finished` notification a run sends its starter as it
    ends on its own (never on a cancel: whoever cancelled knows already).
    Its subject is the flow run; the title names the flow and the status,
    the body the reason."""
    from oc8.channels.replies import USUAL, classification_of_flow
    from oc8.data_rights.results import flow_hidden
    from oc8.notifications.service import notify

    if run.started_by is None:
        return
    flow_name = await db.scalar(
        select(m.Flow.name)
        .join(m.FlowVersion, m.FlowVersion.flow_id == m.Flow.id)
        .where(m.FlowVersion.id == run.flow_version_id)
    )
    name = flow_name or (spec.id if spec is not None else "")
    verb = {
        "completed": ("completed", "abgeschlossen"),
        "failed": ("failed", "fehlgeschlagen"),
        "rejected": ("rejected", "abgelehnt"),
    }[run.status]
    ending = _ending_stage(run, spec) if run.status == "failed" else None
    # What a stage failed on may quote any stage before it, and what started the run.
    show_error = ending is None or (
        await _starter_sees_stage_work(db, run, spec, ending)
        and (_never_ran(run, ending) or not await flow_hidden(db, run, member_id=run.started_by))
    )
    done = ("Every stage has finished.", "Alle Stufen sind fertig.")
    reason = _finished_reason(run, spec, show_error=show_error) or done
    # Without the error: names that people gave, and oc8's own words.
    neutral = _finished_reason(run, spec, show_error=False) or done
    quotes = reason != neutral and ending is not None and not _never_ran(run, ending)
    title = (f"Flow '{name}' {verb[0]}", f"Flow '{name}' {verb[1]}")
    await notify(
        db,
        tenant_id=run.tenant_id,
        member_ids=[run.started_by],
        kind="flow.finished",
        subject_id=run.id,
        title=title,
        body=reason,
        link=f"/flows?runId={run.id}",
        classification=await classification_of_flow(db, run) if quotes else USUAL,
        neutral_text=f"{title[1]}\n{neutral[1]}",
    )


#: The run statuses an unhandled stage outcome ends a run with at once.
ENDS_RUN: frozenset[str] = frozenset({"failed", "rejected"})


async def _stop_open_stages(
    db: AsyncSession, run: m.FlowRun, spec: FlowSpec, ending: str = "failed"
) -> None:
    """Stop every stage still running or waiting because the run ends as
    `ending` (failed or rejected): each is marked `skipped` and the work it
    has open (an agent run, an approval card, a handoff) is withdrawn. The
    caller ends the run in the same transaction, so nothing withdrawn here
    records back into it."""
    for stage in spec.stages:
        if _status(run, stage.id) in OPEN:
            set_stage(run, stage.id, status="skipped", error=f"flow {ending}")
    await _withdraw_open_work(db, run, principal=None, actor_type="system")


async def _end_unhandled(db: AsyncSession, run: m.FlowRun, spec: FlowSpec, ending: str) -> None:
    """A stage ended as `ending` and nothing listens to it: stop the stages
    still open and end the run as `ending` now, rather than wait for them."""
    await _stop_open_stages(db, run, spec, ending)
    await end_run(db, run, ending, spec)


def _end_status(run: m.FlowRun, spec: FlowSpec) -> str:
    unhandled = {e.rpartition(".")[2] for e in stages_by_outcome(run) if not _handled(spec, e)}
    if "failed" in unhandled:
        return "failed"
    if "rejected" in unhandled:
        return "rejected"
    return "completed"


async def settle(
    db: AsyncSession, run: m.FlowRun, spec: FlowSpec, *, end: bool = True
) -> list[Stage]:
    """Advance the run's stages to a fixed point and return the ones to fire.

    A stage whose trigger is satisfied fires (marked `running` or `waiting`)
    when its condition holds and is `skipped` otherwise; a stage whose trigger
    can no longer be satisfied is `skipped` as well. Skips emit
    `<id>.skipped`, so the loop repeats until nothing changes. A condition
    that cannot be evaluated fails its stage; if nothing listens to that,
    the run ends `failed` at once. When no stage is open and none fires, the
    run ends -- unless `end` is False, which leaves that to the caller (a
    repeat that may settle its own outcome instead). The caller holds the
    run's lock.
    """
    to_fire: list[Stage] = []
    changed = True
    while changed:
        changed = False
        for stage in spec.stages:
            if _status(run, stage.id) is not None:
                continue  # each stage fires or is skipped at most once per run
            # Read fresh: a skip earlier in this pass may already satisfy it.
            satisfied, impossible = _reachable(run, stage, stages_by_outcome(run))
            holds = False
            if satisfied:
                try:
                    holds = condition_ok(stage.condition, run.context)
                except (FlowError, TypeError, ValueError) as exc:
                    # A condition that cannot be evaluated (malformed, or
                    # comparing values of different types) fails its stage
                    # rather than break the transition that reached it.
                    error = f"The condition {stage.condition!r} could not be evaluated: {exc}"
                    set_stage(run, stage.id, kind=stage.kind, status="failed", error=error)
                    if not _handled(spec, f"{stage.id}.failed"):
                        await _end_unhandled(db, run, spec, "failed")
                        return []
                    changed = True
                    continue
            if holds:
                status = "running" if stage.kind in RUNNING_KINDS else "waiting"
                set_stage(run, stage.id, kind=stage.kind, status=status)
                to_fire.append(stage)
                changed = True
            elif satisfied or impossible:
                set_stage(run, stage.id, kind=stage.kind, status="skipped")
                changed = True
    run.current_stages = [s.id for s in spec.stages if _status(run, s.id) in OPEN]
    if not run.current_stages and end:
        await end_run(db, run, _end_status(run, spec), spec)
    else:
        await db.flush()
    return to_fire


async def fire_stages(
    db: AsyncSession, run: m.FlowRun, spec: FlowSpec, stages: list[Stage]
) -> None:
    """Fire stages `settle` returned, through the firer of each one's kind.

    A stage that cannot fire (no firer for its kind, or the firer raises
    `FlowError` or `HandoffError`) settles as `failed` with the reason, so the transition that
    triggered it (a handoff completed, an approval decided) still stands.

    Firers run inside the caller's transaction and must not commit: the
    caller holds the flow run's lock and commits. A firer that needs a
    committing call, such as `enqueue_run`, defers it to after commit.
    """
    # What each stage was given when it was selected: a firer that failed an
    # earlier stage may have sent the run back (a nested repeat), re-arming
    # or re-firing a stage of this list in another round.
    given = {s.id: (_status(run, s.id), round_of(stage_state(run, s.id))) for s in stages}
    for stage in stages:
        if run.status != "running":
            return  # an earlier stage's failure ended the run
        state = stage_state(run, stage.id)
        status, round_no = given[stage.id]
        if status not in OPEN or (state.get("status"), round_of(state)) != (status, round_no):
            continue  # no longer the stage that was selected
        firer = FIRERS.get(stage.kind)
        error = "stage kind not available"
        if firer is not None:
            try:
                await firer(db, run, spec, stage)
                continue
            except (FlowError, HandoffError) as exc:
                # HandoffError: e.g. the mapped payload fails the handoff
                # type's schema (PayloadInvalid).
                error = str(exc)
        await _apply_outcome(db, run, spec, stage, "failed", error=error)


async def _advance(db: AsyncSession, run: m.FlowRun, spec: FlowSpec) -> None:
    await fire_stages(db, run, spec, await settle(db, run, spec))


#: How many earlier rounds a stage's `__history` keeps (the newest), and the
#: longest text an archived entry keeps.
HISTORY_ENTRIES = 20
HISTORY_TEXT_CHARS = 500
#: The longest reason a repeat keeps for `{{repeat.reason}}`.
REPEAT_REASON_CHARS = 1000
#: The stage-state fields an archived round keeps.
_HISTORY_FIELDS = (
    "status",
    "result",
    "error",
    "run_id",
    "approval_id",
    "batch_id",
    "handoff_id",
)


def rule_round(run: m.FlowRun, rule_stage_id: str) -> int:
    """The round a repeat rule is in: 1 until it first sent the run back."""
    rules = (run.context or {}).get(REPEAT_KEY)
    current = rules.get(rule_stage_id) if isinstance(rules, dict) else None
    return round_of(current) if isinstance(current, dict) else 1


def _capped(value: Any) -> Any:
    """`value` with every text cut to `HISTORY_TEXT_CHARS`."""
    if isinstance(value, str):
        return value[:HISTORY_TEXT_CHARS]
    if isinstance(value, dict):
        return {str(k): _capped(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_capped(v) for v in value]
    return value


def words_withhold_account(run: m.FlowRun, author: uuid.UUID | None) -> bool:
    """Whether words `author` sends the run back with end its use of the
    account of `started_by`, the member whose account its stages use."""
    return author is None or author != run.started_by


def repeats(stage: Stage, outcome: str, run: m.FlowRun) -> bool:
    """Whether `outcome` sends the run back by the stage's repeat rule: it is
    the rule's `when` and the rule has rounds left."""
    rule = stage.repeat
    return rule is not None and outcome == rule.when and rule_round(run, stage.id) - 1 < rule.max


def stages_still_to_run(run: m.FlowRun, spec: FlowSpec, stage: Stage) -> frozenset[str]:
    """The stages that may have work to do once `stage` sends the run back: its
    round, every other stage that has not ended (one that can no longer be
    reached is `skipped` by then), and the round one of those may repeat."""
    ahead = set(round_set(spec, stage))
    for other in spec.stages:
        if other.id in ahead or _status(run, other.id) in SETTLED:
            continue
        ahead.add(other.id)
        if other.repeat is not None and repeats(other, other.repeat.when, run):
            ahead |= round_set(spec, other)
    return frozenset(ahead)


async def _go_back(
    db: AsyncSession,
    run: m.FlowRun,
    spec: FlowSpec,
    stage: Stage,
    reason: str,
    reason_source: str,
    *,
    by_person: bool = False,
    decided_by: uuid.UUID | None = None,
    private_words: bool = False,
) -> bool:
    """Send the run back by `stage`'s repeat rule: its round set (`back_to`
    and everything downstream of it) runs again as the next round.

    The open work of those stages (agent runs of every round and attempt,
    approval cards, batches, handoffs) is withdrawn; each stage's state is
    archived to `__history` (the newest `HISTORY_ENTRIES`, texts capped) and
    replaced by `{round}`; the rule's round and reason go to `__repeat`; then
    the run settles, so `back_to` fires again and the rest follows. Late ends
    of the withdrawn work no longer match their stage's run, card, batch or
    handoff and are ignored. The rule stage's history entry keeps the reason
    that sent the run back and where it came from (`reason_source`:
    `approval` or `error`), so a reader can be shown it per round. When a
    person wrote the reason (`by_person`, the member `decided_by`), the flow
    answers to them from here on (`asker_after_words`), and it uses nobody's
    account any more unless they are the member whose account its stages use,
    `started_by`. `private_words`: an agent wrote it for them, out of a
    conversation of theirs, and the next round reads it.

    `back_to` may be skipped in the new round (its condition no longer
    holds), and with it every stage downstream. Then nothing re-ran: the
    rule stage settles with its `when` outcome after all (False is
    returned) and the caller follows it as usual -- its listeners, or the
    run ends `rejected`/`failed` -- rather than the run ending `completed`
    after a rejection. The stages downstream of the rule stage were skipped
    with the round, so they are re-armed: the caller's settle judges them
    against the restored outcome (a `finance.rejected` listener fires). True
    when the run went back. The caller holds the run's lock; never commits."""
    members = round_set(spec, stage)
    next_round = rule_round(run, stage.id) + 1
    await withdraw_stage_work(db, run, members)
    context = dict(run.context or {})
    histories = dict(context.get(HISTORY_KEY) or {})
    at = dt.datetime.now(dt.UTC).isoformat()
    for stage_id in sorted(members):
        state = stage_state(run, stage_id)
        if state.get("status") is not None:
            entry: dict[str, Any] = {"round": round_of(state)}
            entry.update({key: _capped(state.get(key)) for key in _HISTORY_FIELDS})
            if stage_id == stage.id:
                entry["reason"] = (reason or "")[:REPEAT_REASON_CHARS]
                entry["reason_source"] = reason_source
            entry["at"] = at
            kept = list(histories.get(stage_id) or [])
            histories[stage_id] = [*kept, entry][-HISTORY_ENTRIES:]
    rules = dict(context.get(REPEAT_KEY) or {})
    rules[stage.id] = {
        "round": next_round,
        "reason": (reason or "")[:REPEAT_REASON_CHARS],
        "from": stage.id,
    }
    if by_person:
        before = await flow_run_asker(db, run)
        after = await asker_after_words(
            db, before, tenant_id=run.tenant_id, words=reason, author=decided_by
        )
        if after != before:
            context[FLOW_ASKER_KEY] = asker_stamp(after)[ASKER_KEY]
        if words_withhold_account(run, decided_by):
            context[FLOW_WITHHELD_KEY] = True
        # The next round is told the words (`{{repeat.reason}}`).
        context[FLOW_AREAS_KEY] = with_colleagues_words(context.get(FLOW_AREAS_KEY))
    if private_words:
        context[FLOW_AREAS_KEY] = with_private_words(context.get(FLOW_AREAS_KEY))
    run.context = {**context, HISTORY_KEY: histories, REPEAT_KEY: rules}
    ended = stage_state(run, stage.id)
    for stage_id in members:
        replace_stage(run, stage_id, {"round": next_round})
    to_fire = await settle(db, run, spec, end=False)
    if run.status != "running":
        return True  # settling ended it (a condition that could not be read)
    if all(_status(run, stage_id) in (None, "skipped") for stage_id in members):
        # Nothing re-ran: the rule stage keeps the outcome it ended with,
        # and what follows it is judged against that outcome again.
        replace_stage(run, stage.id, {**ended, "round": next_round})
        for stage_id in members & downstream_of(spec, stage.id):
            replace_stage(run, stage_id, {"round": next_round})
        return False
    if not run.current_stages:
        await end_run(db, run, _end_status(run, spec), spec)
        return True
    await fire_stages(db, run, spec, to_fire)
    return True


async def _apply_outcome(
    db: AsyncSession,
    run: m.FlowRun,
    spec: FlowSpec,
    stage: Stage,
    outcome: str,
    *,
    result: dict[str, Any] | None = None,
    error: str | None = None,
    failure: dict[str, Any] | None = None,
    reason: str | None = None,
    reason_source: str | None = None,
    decided_by: uuid.UUID | None = None,
    private_words: bool = False,
    repeatable: bool = True,
) -> None:
    fields: dict[str, Any] = {"kind": stage.kind, "status": outcome}
    if result is not None:
        fields["result"] = result
    if error is not None:
        fields["error"] = error
        # Set (or cleared) with the error it explains, never left over from
        # an earlier one.
        fields["failure"] = failure
    set_stage(run, stage.id, **fields)
    if repeatable and repeats(stage, outcome, run):
        # Recorded first, so the round's history shows how it ended.
        source = reason_source or ("approval" if stage.kind == "approval" else "error")
        why = reason if reason is not None else (error or "")
        by_person = reason_source == "approval" and bool((reason or "").strip())
        if await _go_back(
            db,
            run,
            spec,
            stage,
            why,
            source,
            by_person=by_person,
            decided_by=decided_by,
            private_words=private_words,
        ):
            return
    if outcome in ENDS_RUN and not _handled(spec, f"{stage.id}.{outcome}"):
        await _end_unhandled(db, run, spec, outcome)
        return
    await _advance(db, run, spec)


async def _adopt_legacy_run(db: AsyncSession, run: m.FlowRun, recording: str) -> None:
    """Give a run started before stage states existed its stage states.

    The old engine only fired handoff stages and kept no per-stage record, so
    the run's handoffs say which stages fired and how they ended. Stages
    without a handoff stay pending; settling decides them (a false condition
    still skips them), and fired ones never fire twice. The stage being
    recorded stays open so its outcome is applied, not mistaken for one the
    old engine already acted on.
    """
    handoffs = (
        (await db.execute(select(m.Handoff).where(m.Handoff.flow_run_id == run.id))).scalars().all()
    )
    mapping = run.context.get("__handoff_stage", {})
    run.context = {**run.context, "stages": {}}
    for handoff in handoffs:
        stage_id = mapping.get(str(handoff.id))
        if stage_id is None:
            continue
        settled = handoff.status in ("completed", "rejected") and stage_id != recording
        status = handoff.status if settled else "waiting"
        set_stage(run, stage_id, kind="handoff", status=status, handoff_id=str(handoff.id))


async def record_outcome(
    db: AsyncSession,
    *,
    flow_run_id: uuid.UUID,
    stage_id: str,
    outcome: str,
    result: dict[str, Any] | None = None,
    error: str | None = None,
    failure: dict[str, Any] | None = None,
    reason: str | None = None,
    reason_source: str | None = None,
    decided_by: uuid.UUID | None = None,
    private_words: bool = False,
    repeatable: bool = True,
    expect: Mapping[str, str] | None = None,
) -> None:
    """Record how a stage ended and settle the run.

    Locks the flow run so two stages ending at the same moment settle one
    after the other: a join sees both outcomes exactly once. A stage that is
    not open (running or waiting) -- settled already, or re-armed by a
    repeat and not fired again yet --, an unknown stage and a run that is no
    longer running are ignored, and so is a stage whose state no longer names what `expect`
    names (the work that ended belongs to an earlier round). The caller
    commits.

    An outcome that is the stage's repeat `when`, with rounds left, sends the
    run back (`_go_back`) instead of settling; `reason` (else `error`) is what
    `{{repeat.reason}}` reads in the next round, `decided_by` the member who
    wrote it on an approval. `repeatable=False` settles
    it all the same (an approval card that expired rather than was decided).
    `failure` is the error as a code the UI words (`{"code": ...}`), when
    the error has one.
    """
    if outcome == "skipped":
        raise FlowError("only the flow engine skips a stage")
    run = await db.get(m.FlowRun, flow_run_id, with_for_update=True, populate_existing=True)
    if run is None or run.status != "running":
        return
    version = await db.get(m.FlowVersion, run.flow_version_id)
    if version is None:
        return
    spec = parse_flow_spec(version.spec)
    stage = next((s for s in spec.stages if s.id == stage_id), None)
    if stage is None:
        return
    if outcome not in OUTCOMES[stage.kind] and outcome != "failed":
        raise FlowError(f"'{outcome}' is not an outcome of a {stage.kind} stage")
    if "stages" not in run.context:
        await _adopt_legacy_run(db, run, recording=stage_id)
    if _status(run, stage_id) not in OPEN:
        # Settled already, or not fired (yet) in this round: a stage a
        # repeat re-armed never takes a late outcome of an earlier round.
        return
    if expect is not None:
        state = stage_state(run, stage_id)
        if any(state.get(key) != value for key, value in expect.items()):
            return
    await _apply_outcome(
        db,
        run,
        spec,
        stage,
        outcome,
        result=result,
        error=error,
        failure=failure,
        reason=reason,
        reason_source=reason_source,
        decided_by=decided_by,
        private_words=private_words,
        repeatable=repeatable,
    )


async def start_flow_run(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    flow_version: m.FlowVersion,
    spec: FlowSpec,
    context: dict[str, Any],
    started_by: uuid.UUID | None = None,
    trigger_key: str | None = None,
    started_by_trigger_id: uuid.UUID | None = None,
) -> m.FlowRun:
    """Start a run of `flow_version` and fire its first stages. A trigger's
    start (`oc8.collab.flow_triggers`) also records its `trigger_key`
    (unique per tenant) and `started_by_trigger_id`; only it knows a cause
    (`FLOW_ASKER_KEY`), a start by hand answers to `started_by`."""
    if started_by_trigger_id is None:
        reserved = (FLOW_ASKER_KEY, FLOW_AREAS_KEY)
        context = {key: value for key, value in context.items() if key not in reserved}
    run = m.FlowRun(
        tenant_id=tenant_id,
        flow_version_id=flow_version.id,
        status="running",
        # `stages` is reserved for stage states; start data cannot claim it.
        context={**context, "stages": {}},
        trigger_event=spec.trigger.event,
        current_stages=[],
        started_by=started_by,
        trigger_key=trigger_key,
        started_by_trigger_id=started_by_trigger_id,
    )
    db.add(run)
    await db.flush()
    await _advance(db, run, spec)
    return run


async def advance_flow_run(
    db: AsyncSession, *, run: m.FlowRun, spec: FlowSpec, completed_stage_id: str
) -> m.FlowRun:
    """Record that a stage completed on a run the caller already holds."""
    stage = next((s for s in spec.stages if s.id == completed_stage_id), None)
    if stage is not None and run.status == "running" and _status(run, stage.id) not in SETTLED:
        await _apply_outcome(db, run, spec, stage, "completed")
    return run


async def _on_handoff_outcome(db: AsyncSession, handoff: m.Handoff, outcome: str) -> None:
    if handoff.flow_run_id is None:
        return
    run = await db.get(m.FlowRun, handoff.flow_run_id)
    if run is None:
        return
    stage_id = run.context.get("__handoff_stage", {}).get(str(handoff.id))
    if stage_id is None:
        return
    # Only the stage's current handoff: one of an earlier round, ending late,
    # decides nothing.
    await record_outcome(
        db,
        flow_run_id=run.id,
        stage_id=stage_id,
        outcome=outcome,
        expect={"handoff_id": str(handoff.id)},
    )


async def on_handoff_completed(db: AsyncSession, handoff: m.Handoff) -> None:
    """If a completed handoff belongs to a flow run, settle its stage."""
    await _on_handoff_outcome(db, handoff, "completed")


async def on_handoff_rejected(db: AsyncSession, handoff: m.Handoff) -> None:
    """If a rejected handoff belongs to a flow run, settle its stage as
    `rejected`. Called by the reject route only: a cancel's own rejections
    must not drive the flow."""
    await _on_handoff_outcome(db, handoff, "rejected")


async def _withdraw_open_work(
    db: AsyncSession, run: m.FlowRun, *, principal: Principal | None, actor_type: str
) -> None:
    """Withdraw what a stopping run still has open. Flushes only; the run's
    own status is the caller's.

    Every handoff of the run that has not finished is rejected (the same
    transition a person's reject makes, so its status events fire), and an
    agent run working an accepted handoff's task is cancelled through the
    operator cancel the run screen uses. Every agent-stage run not ended yet
    (of every round and attempt) is cancelled, and one waiting for an answer
    is woken so the cancel ends it, its questions closed: nobody will answer
    them now. Every for-each stage's batch not ended yet is stopped as the
    system (`stop_flow_batches`: its runs cancelled the same way, its open
    rows skipped, no notification), and the stage keeps the table its batch
    got to (`keep_stopped_tables`). Every pending approval card of the run
    is expired.

    Whatever is withdrawn here reports its end after commit, and
    `record_outcome` ignores it: by then the run is no longer running."""
    await _withdraw(db, run, None, principal=principal, actor_type=actor_type)
    from oc8.collab.flow_for_each_stage import keep_stopped_tables

    await keep_stopped_tables(db, run)


async def withdraw_stage_work(db: AsyncSession, run: m.FlowRun, stage_ids: Collection[str]) -> None:
    """Withdraw the open work of `stage_ids` only, as the system, while the
    run goes on (a repeat sends them back): their handoffs, agent runs of
    every round and attempt, batches and approval cards, the same way
    `_withdraw_open_work` does for a whole run. Their ends report after
    commit and no longer match their stage's current run, batch, card or
    handoff, so they settle nothing. The caller holds the run's lock;
    flushes only."""
    await _withdraw(db, run, frozenset(stage_ids), principal=None, actor_type="system")


async def _withdraw(
    db: AsyncSession,
    run: m.FlowRun,
    stage_ids: frozenset[str] | None,
    *,
    principal: Principal | None,
    actor_type: str,
) -> None:
    """The open work of `stage_ids` (None: every stage of the run)."""
    from oc8.batches.driver import stop_flow_batches
    from oc8.collab.flow_approval_stage import withdraw_run_cards
    from oc8.collab.flow_context import FLOW_SOURCE
    from oc8.runtime.cancellation import record_operator_cancel, wake_input_wait
    from oc8.runtime.states import TERMINAL

    if stage_ids is not None and not stage_ids:
        return
    terminal_runs = [s.value for s in TERMINAL]
    mapping = (run.context or {}).get("__handoff_stage") or {}
    handoffs = (
        (await db.execute(select(m.Handoff).where(m.Handoff.flow_run_id == run.id))).scalars().all()
    )
    for handoff in handoffs:
        if handoff.status not in ("pending", "accepted", "in_progress"):
            continue
        if stage_ids is not None and mapping.get(str(handoff.id)) not in stage_ids:
            continue
        if handoff.target_task_id is not None:
            agent_runs = (
                (
                    await db.execute(
                        select(m.AgentRun).where(
                            m.AgentRun.task_id == handoff.target_task_id,
                            m.AgentRun.state.not_in(terminal_runs),
                        )
                    )
                )
                .scalars()
                .all()
            )
            for agent_run in agent_runs:
                await record_operator_cancel(
                    db,
                    run=agent_run,
                    principal=principal,
                    actor_id=None,
                    resource_extra={"flow_run_id": str(run.id)},
                    actor_type=actor_type,
                )
        await reject_handoff(db, handoff)

    # By the idempotency key, not the stage's `run_id`: a run enqueued a
    # moment ago may not carry its stage's stamp yet. A stage's runs are
    # `flow:<run>:<stage>` and `flow:<run>:<stage>:<round/attempt>`; stage ids
    # hold no `:`, so neither matches another stage's.
    prefix = f"flow:{run.id}:"
    if stage_ids is None:
        keys = m.AgentRun.idempotency_key.startswith(prefix, autoescape=True)
    else:
        keys = or_(
            *(
                or_(
                    m.AgentRun.idempotency_key == prefix + stage_id,
                    m.AgentRun.idempotency_key.startswith(prefix + stage_id + ":", autoescape=True),
                )
                for stage_id in sorted(stage_ids)
            )
        )
    stage_runs = (
        (
            await db.execute(
                select(m.AgentRun).where(
                    m.AgentRun.source == FLOW_SOURCE,
                    keys,
                    m.AgentRun.state.not_in(terminal_runs),
                )
            )
        )
        .scalars()
        .all()
    )
    for agent_run in stage_runs:
        await record_operator_cancel(
            db,
            run=agent_run,
            principal=principal,
            actor_id=None,
            resource_extra={"flow_run_id": str(run.id)},
            cancellation_kind=FLOW_CANCELLED_KIND,
            actor_type=actor_type,
        )
        await wake_input_wait(db, agent_run)

    await stop_flow_batches(db, flow_run_id=run.id, stage_ids=stage_ids)
    await withdraw_run_cards(db, run.id, stage_ids=stage_ids)


async def end_run_without_spec(db: AsyncSession, run: m.FlowRun, status: str = "failed") -> None:
    """End a run whose spec cannot be read (its version is gone, or it no
    longer parses), so nothing can settle it any more: every stage still
    open is marked `skipped`, the work the run still has open is withdrawn
    (`_withdraw_open_work`), and the run ends as `status`. The caller holds
    the run's lock and commits."""
    stages = (run.context or {}).get("stages") or {}
    for stage_id, state in stages.items():
        if isinstance(state, dict) and state.get("status") in OPEN:
            set_stage(run, stage_id, status="skipped", error=f"flow {status}")
    await _withdraw_open_work(db, run, principal=None, actor_type="system")
    await end_run(db, run, status)


#: The flow run statuses a cancel may still stop.
CANCELLABLE: frozenset[str] = frozenset({"running", "suspended"})
#: The error a stage still open when its run was cancelled shows.
CANCELLED_STAGE = "The flow run was cancelled"


async def cancel_flow_run(
    db: AsyncSession, run: m.FlowRun, *, principal: Principal | None = None
) -> m.FlowRun:
    """Stop a flow run and the steps it still has open.

    The run is marked `cancelled` first and every stage still open
    `skipped`; then its open work is withdrawn (`_withdraw_open_work`), so
    nothing withdrawn can record back into it. Completed steps keep their
    history. A cancel sends no `flow.finished`: whoever cancelled knows
    already. A run that already ended raises `FlowError`; the caller commits.
    """
    if run.status not in CANCELLABLE:
        raise FlowError(f"flow run is already {run.status}")
    run.status = "cancelled"
    run.current_stages = []
    run.finished_at = dt.datetime.now(dt.UTC)
    stages = (run.context or {}).get("stages") or {}
    for stage_id, state in stages.items():
        if isinstance(state, dict) and state.get("status") in OPEN:
            set_stage(run, stage_id, status="skipped", error=CANCELLED_STAGE)
    await db.flush()
    await _withdraw_open_work(db, run, principal=principal, actor_type="operator")
    from oc8.realtime.bus import get_event_bus

    await get_event_bus().publish_event(
        run.tenant_id,
        "flow_run.status",
        {"flow_run_id": str(run.id), "status": run.status},
        source=f"oc8/flow_run/{run.id}",
    )
    return run
