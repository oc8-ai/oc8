"""The run worker's housekeeping, as public functions.

Every process that consumes the run queue must run these sweeps: Community's
`oc8 worker`, and any edition that wraps the run worker in its own entrypoint.
They used to live inside the CLI, so an edition with its own entrypoint had to
copy the list -- and one that did not copy it ran none of them: a run whose
worker died stayed `running` for good and kept its agent busy, queued runs
whose publish was lost were never started, and knowledge reconciliation never
ran. Pass `run_worker_housekeeping` as the run worker's `housekeeping` and call
`run_worker_startup` once before consuming.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from oc8.agent.usage_limits import prune_all_usage_counters
from oc8.agent_tests.suites import sweep_all_suites
from oc8.batches.driver import sweep_all_batches
from oc8.chat.audio_files import fail_all_stale_transcriptions
from oc8.chat.temporary import purge_all_temporary_chats
from oc8.collab.flow_agent_stage import sweep_all_flow_agent_stages
from oc8.collab.flow_approval_stage import (
    expire_all_due_flow_approvals,
    sweep_all_flow_approval_stages,
)
from oc8.collab.flow_finished import sweep_all_finished_triggers
from oc8.collab.flow_for_each_stage import sweep_all_flow_for_each_stages
from oc8.connections.consolidate import consolidate_all_tenants
from oc8.connections.pins import log_foreign_connections
from oc8.conversations.log import prune_all_tenants as prune_all_conversation_logs
from oc8.data_rights.review import tell_all_administrators
from oc8.evidence.sweep import sweep_evidence
from oc8.knowledge.reconcile import sweep_knowledge_deletions
from oc8.knowledge.schedule import run_source_schedules
from oc8.learning.archive import archive_all_unused_lessons
from oc8.notifications.service import prune_read_notifications
from oc8.records.registry import prune_expired_links
from oc8.runtime.reconcile import (
    close_abandoned_runs,
    close_force_stopped_runs,
    recover_stranded_runs,
    release_stale_running_agents,
    wake_cancelled_parked_runs,
)
from oc8.sandbox import get_sandbox_driver
from oc8.world.retention import prune_world_history
from oc8.world.touches import backfill_touches, make_up_events

logger = logging.getLogger(__name__)


async def _reap_orphans() -> Any:
    return await get_sandbox_driver().reap_orphans()


async def _run(name: str, sweep: Callable[[], Awaitable[Any]]) -> None:
    # One failing sweep must not skip the ones after it: a broken evidence
    # archive would otherwise also stop runs being freed.
    try:
        await sweep()
    except Exception:
        logger.exception("worker housekeeping: %s failed", name)


async def run_worker_startup() -> None:
    """Once, before consuming. A worker killed mid-run never ran its teardown,
    so its containers are still alive with a live run-scoped token: only
    containers of FINISHED runs are removed, so this is safe with several
    workers. Then a run committed as queued whose stream entry never landed is
    published again -- the timer repeats it, this pass makes a restart the
    recovery. First of all, old per-department tool setups are folded into
    shared logins (`connections.consolidate`; once per tenant, a no-op after
    that), so no run starts on a setup about to change. Last, the agents and
    departments set to another department's connection are named in the log
    (`connections.pins`)."""
    await _run("consolidate_connections", consolidate_all_tenants)
    await _run("reap_orphans", _reap_orphans)
    await _run("recover_stranded_runs", recover_stranded_runs)
    await _run("log_foreign_connections", log_foreign_connections)


async def run_worker_housekeeping() -> None:
    """One tick of the run worker's timer. Order matters:

    1. close runs whose executor stopped beating, freeing their agents; then
       force-stopped runs whose owner fell silent, sooner (`Stopp erzwingen`);
    2. free agents shown "running" whose run's process died before its commit;
    3. republish queued runs nothing will start -- after 1, so a run whose
       agent this tick freed is already a candidate;
    4. wake runs parked on an approval whose stop could not wake them, so
       they end instead of waiting on a decision nobody will make -- after
       the cheap sweeps above, since a wake may wait on a held row (bounded
       per tick);
    5. reap containers of finished runs;
    6. archive evidence (inert unless OC8_EVIDENCE_SWEEP_ENABLED) -- after the
       close, so a run closed this tick is archived on the next one;
    7. remove knowledge a sync observed as gone upstream (inert unless
       OC8_KNOWLEDGE_RECONCILE_ENABLED; no network IO, no connector calls);
    8. delete issued record links past their TTL;
    9. delete member notifications read more than 90 days ago;
    10. delete usage-limit counts of windows that are long over;
    11. delete temporary chats idle for a day (a tab closed without leaving
        them); their runs, approvals, audit events and usage records stay;
        then fail chat audio files transcribing for over an hour, whose job
        was lost (`chat.audio_files`), so no chip says "Transcribing" for ever;
    12. grade test runs that ended ungraded and fail test suites running for
        more than 30 minutes -- after 1, so a test run closed this tick is
        graded now;
    13. record batch runs that ended with nobody recording them, fail rows
        whose run vanished and move on idle batches -- after 1, likewise;
    14. start flow agent stages whose start was lost, record stage runs
        that ended with nobody recording them and stop stage runs past
        their stage's time limit -- after 1, likewise; then start for-each
        stages whose batch was never created and settle those whose batch
        ended with nobody settling them -- after 13, so a batch that ended
        this tick settles its stage on the same tick;
    15. expire flow approval cards past their expiry (the stage counts as
        rejected) and record flow approval stages whose card was decided or
        expired with nobody recording it -- expiry first, so a card expired
        this tick whose recording was lost is caught on the same tick; then
        start the flows whose finished-event trigger's hook was lost
        (`collab.flow_finished`) -- after 1 and 14, so a run or flow ended
        this tick is a candidate once its grace is over;
    16. queue the knowledge source syncs and access sweeps that are due
        (`knowledge.schedule`); the ingestion worker runs them;
    17. archive learned lessons no run recalled for 90 days
        (`learning.archive`) -- once a day per deployment (a Redis gate);
        every other tick is a no-op; then delete messenger conversation
        messages past `conversation_log_retention_days` (`conversations.log`),
        likewise once a day;
    18. tell the administrators, or remind them, that agents wait for a
        decision on who may ask them (`data_rights.review`) -- once a day;
    19. delete what the map remembers of more than 24 months ago, events and
        what agents touched (`world.retention`) -- once a day;
    20. add what agents changed before the map of records kept it
        (`world.touches`) -- once per organisation, some runs a tick; then make
        the events still missing of runs that ended lately and late decisions.

    Only the run queue gets these -- an ingestion job has no containers, no
    agent to free and no evidence on disk. A sandbox runtime syncs its own
    /workspace/output while the leg runs, so there is no output sweep here.
    """
    await _run("close_abandoned_runs", close_abandoned_runs)
    await _run("close_force_stopped_runs", close_force_stopped_runs)
    await _run("release_stale_running_agents", release_stale_running_agents)
    await _run("recover_stranded_runs", recover_stranded_runs)
    await _run("wake_cancelled_parked_runs", wake_cancelled_parked_runs)
    await _run("reap_orphans", _reap_orphans)
    await _run("sweep_evidence", sweep_evidence)
    await _run("sweep_knowledge_deletions", sweep_knowledge_deletions)
    await _run("prune_expired_links", prune_expired_links)
    await _run("prune_read_notifications", prune_read_notifications)
    await _run("prune_usage_counters", prune_all_usage_counters)
    await _run("purge_temporary_chats", purge_all_temporary_chats)
    await _run("fail_stale_transcriptions", fail_all_stale_transcriptions)
    await _run("sweep_agent_test_suites", sweep_all_suites)
    await _run("sweep_agent_batches", sweep_all_batches)
    await _run("sweep_flow_agent_stages", sweep_all_flow_agent_stages)
    await _run("sweep_flow_for_each_stages", sweep_all_flow_for_each_stages)
    await _run("expire_flow_approvals", expire_all_due_flow_approvals)
    await _run("sweep_flow_approval_stages", sweep_all_flow_approval_stages)
    await _run("sweep_finished_triggers", sweep_all_finished_triggers)
    await _run("run_source_schedules", run_source_schedules)
    await _run("archive_unused_lessons", archive_all_unused_lessons)
    await _run("prune_conversation_log", prune_all_conversation_logs)
    await _run("tell_all_administrators", tell_all_administrators)
    await _run("prune_world_history", prune_world_history)
    await _run("backfill_touches", backfill_touches)
    await _run("make_up_events", make_up_events)


__all__ = ["run_worker_housekeeping", "run_worker_startup"]
