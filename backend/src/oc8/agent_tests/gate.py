"""The test gate: a person's publish is checked against the draft's tests.

A publish hook (`agents.publish_hooks`), so it runs inside the publish
transaction and a raise refuses the publish. It applies only to a person's
publish (`current_publish_origin`), of an agent with at least one active case
whose runtime can rehearse; anything else passes untouched -- system
publishes and rollbacks always go through.

The draft's tests are the newest finished suite whose frozen payload hashes
like the new version. `block` refuses unless there is one and every case
passed. `warn` never refuses: it links that suite to the version, or -- with
none -- starts a `publish` suite against the version once the publish has
committed (`start_suite` commits, so it cannot run inside the publish), as
the publisher. A publish that rolls back starts nothing.
"""

from __future__ import annotations

import logging
import uuid
from functools import partial

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agent_tests.suites import NoCases, SuiteRunning, TestsUnavailable, start_suite
from oc8.agents.publish_hooks import register_publish_hook, registered_publish_hooks
from oc8.agents.versioning import current_publish_origin
from oc8.realtime.emit import publish_after_commit
from oc8.runtime.registry import runtime_supports_rehearsal

logger = logging.getLogger(__name__)

HOOK_NAME = "agent_tests"


_UNTESTED = "This configuration has not been tested yet."


class TestsNotPassed(Exception):
    """A `block` agent's draft has no passing test suite."""


async def _active_cases(db: AsyncSession, agent_id: uuid.UUID) -> set[uuid.UUID]:
    return set(
        (
            await db.execute(
                select(m.AgentTestCase.id).where(
                    m.AgentTestCase.agent_id == agent_id,
                    m.AgentTestCase.archived_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )


async def _passed_cases(db: AsyncSession, suite_id: uuid.UUID) -> set[uuid.UUID]:
    return set(
        (
            await db.execute(
                select(m.AgentTestResult.case_id).where(
                    m.AgentTestResult.suite_run_id == suite_id,
                    m.AgentTestResult.verdict == "pass",
                )
            )
        )
        .scalars()
        .all()
    )


async def _draft_suite(
    db: AsyncSession, agent_id: uuid.UUID, digest: bytes
) -> m.AgentTestSuiteRun | None:
    """The newest finished suite of the configuration hashing to `digest`."""
    suite: m.AgentTestSuiteRun | None = await db.scalar(
        select(m.AgentTestSuiteRun)
        .where(
            m.AgentTestSuiteRun.agent_id == agent_id,
            m.AgentTestSuiteRun.state == "done",
            m.AgentTestSuiteRun.payload_hash == digest,
        )
        .order_by(m.AgentTestSuiteRun.started_at.desc(), m.AgentTestSuiteRun.id.desc())
        .limit(1)
    )
    return suite


async def _start_publish_suite(
    tenant_id: uuid.UUID, agent_id: uuid.UUID, version_id: uuid.UUID, member_id: uuid.UUID
) -> None:
    """Start the published version's suite in a session of its own. A suite
    that cannot start is logged: the version is live and shows as not tested."""
    from oc8.db.session import tenant_session

    try:
        async with tenant_session(tenant_id) as db:
            agent = await db.get(m.Agent, agent_id)
            version = await db.get(m.AgentVersion, version_id)
            if agent is None or version is None:
                return
            await start_suite(
                db, agent=agent, member_id=member_id, trigger="publish", version=version
            )
    except (SuiteRunning, TestsUnavailable, NoCases) as exc:
        logger.info(
            "agent tests: no suite for published version %s: %s",
            version_id,
            type(exc).__name__,
        )
    except Exception:
        logger.warning(
            "agent tests: starting the suite of version %s failed", version_id, exc_info=True
        )


async def evaluate_block(
    db: AsyncSession, agent: m.Agent, digest: bytes
) -> tuple[bool, str | None]:
    """The block decision: may a person publish `agent`'s configuration that
    hashes to `digest`? `(True, None)`, or `(False, why)`.

    The one place this is decided: the publish hook raises with `why`, and
    the Tests tab shows the same answer for the current draft
    (`AgentTestsDTO.publish_allowed` / `block_reason`), so the publish bar
    never offers a publish the hook refuses. Always allowed unless the gate
    is `block`, the agent has an active case and its runtime can rehearse.
    Allowed only when the newest finished suite of that configuration
    passed every case that is active now."""
    if agent.test_gate != "block":
        return True, None
    cases = await _active_cases(db, agent.id)
    if not cases or not await runtime_supports_rehearsal(db, agent):
        return True, None
    suite = await _draft_suite(db, agent.id, digest)
    if suite is None:
        return False, _UNTESTED
    not_passed = suite.failed + suite.errored
    if not_passed:
        total = suite.passed + not_passed
        return False, f"{not_passed} of {total} tests did not pass."
    # Every case active now, not only those the suite ran: a case added
    # since has not been run against this configuration.
    if not cases <= await _passed_cases(db, suite.id):
        return False, _UNTESTED
    return True, None


async def test_gate_hook(db: AsyncSession, version: m.AgentVersion) -> None:
    """The publish hook. Raising refuses the publish -- so does any error in
    here (`run_publish_hooks` wraps it), which keeps `block` closed."""
    if current_publish_origin() != "person":
        return
    if not await _active_cases(db, version.agent_id):
        return
    agent = await db.get(m.Agent, version.agent_id)
    if agent is None:
        raise TestsNotPassed("The agent is gone.")
    if not await runtime_supports_rehearsal(db, agent):
        return
    allowed, reason = await evaluate_block(db, agent, version.payload_hash)
    if not allowed:
        raise TestsNotPassed(reason or _UNTESTED)
    suite = await _draft_suite(db, agent.id, version.payload_hash)
    if suite is not None:
        # A suite already linked to an earlier version of the same
        # configuration keeps that link.
        if suite.agent_version_id is None:
            suite.agent_version_id = version.id
            await db.flush()
        return
    if version.published_by is None:
        logger.info("agent tests: no suite queued for version %s: nobody published it", version.id)
        return
    publish_after_commit(
        db,
        partial(
            _start_publish_suite,
            version.tenant_id,
            version.agent_id,
            version.id,
            version.published_by,
        ),
    )


def register_test_gate() -> None:
    """Register the hook once; a second call (every `create_app`) is a no-op."""
    if HOOK_NAME not in registered_publish_hooks():
        register_publish_hook(HOOK_NAME, test_gate_hook)
