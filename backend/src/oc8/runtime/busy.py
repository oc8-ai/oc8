"""When a queued run must wait for another run (`holds_run`), and whether a
run has started before (`has_started`).

`holds_run` is the one rule the executor's start check
(`executor.execute_run`) and the stranded-run sweep
(`reconcile.recover_stranded_runs`) share, so the sweep never republishes a
run the executor would only defer again. `has_started` is the fact the
executor's pause rule and intake's conversation coalescing share.

* Any run: another run of the same agent is RUNNING (one run per agent).
* A run of a conversation (`coalesce_key` beginning with
  `CONVERSATION_COALESCE_PREFIX`): also any earlier-created run of the same
  agent and the SAME conversation that has not ended -- waiting for an
  approval or an answer, or queued again after one was decided. The
  conversation's runs go first in, first out, so a customer's next message
  never answers before a held reply is sent. "Earlier" is `created_at`, then
  `id` (time-ordered), so two runs never wait for each other.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import ColumnElement, and_, exists, or_, tuple_

from oc8 import models as m
from oc8.conversations.log import CONVERSATION_COALESCE_PREFIX
from oc8.runtime.states import TERMINAL, RunState


def has_started(run_id: Any) -> ColumnElement[bool]:
    """Whether the run `run_id` (a value or a column) has been running before
    -- one parked on an approval or a question and queued again by the
    answer, rather than a fresh one. Its state history says so: `AgentRun`
    keeps no start time of its own."""
    return exists().where(
        m.RunStateTransition.run_id == run_id,
        m.RunStateTransition.to_state == RunState.RUNNING.value,
    )


def is_conversation_key(coalesce_key: str | None) -> bool:
    return bool(coalesce_key) and str(coalesce_key).startswith(CONVERSATION_COALESCE_PREFIX)


def holds_run(run: Any, other: Any) -> ColumnElement[bool]:
    """`other` (an alias of `AgentRun`) keeps `run` (`AgentRun` or an alias
    of it) from starting now."""
    same_conversation_earlier = and_(
        run.coalesce_key.startswith(CONVERSATION_COALESCE_PREFIX, autoescape=True),
        other.coalesce_key == run.coalesce_key,
        other.state.notin_([s.value for s in TERMINAL]),
        tuple_(other.created_at, other.id) < tuple_(run.created_at, run.id),
    )
    return and_(
        other.agent_id == run.agent_id,
        other.id != run.id,
        or_(other.state == RunState.RUNNING.value, same_conversation_earlier),
    )
