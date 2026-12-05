"""Isolated agent runtime (§8.1/§8.5): each run executes in its own Docker
container — a thin, credential-free execution shell that drives the run over the
control-plane internal API. Provider keys, MCP credentials and the secret-store
KEK never enter the container; the container gets only a run-scoped token and the
internal URL. This is the local-dev (Docker) form of the one-container-per-agent
model; gVisor/K8s trust tiers and NetworkPolicy come later.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agent.engine import CancelCheck, InboxCheck, RunResult, _max_steps, open_run_task
from oc8.agent.rehearsal import is_rehearsal
from oc8.agent.view_images import CARRIED_KEY, PENDING_KEY, carry_viewed_images
from oc8.agents.versioning import resolve_version
from oc8.auth import get_identity_provider
from oc8.config import get_settings
from oc8.metering import check_budget, trigger_budget_hard_stop
from oc8.observability import record_budget_exceeded
from oc8.realtime.emit import record_activity
from oc8.runtime.input_files import (
    INPUT_SEEDED_KEY,
    INPUT_SUBDIR,
    InputFiles,
    input_note,
    run_input_files,
)
from oc8.runtime.run_state import pack_files
from oc8.runtime.start_phase import (
    PROVISIONING,
    START_PHASES,
    STARTING,
    clear_start_phase,
    set_start_phase,
)
from oc8.runtime.workspace import run_output_sandbox
from oc8.runtime.workspace_state import load_workspace, save_workspace
from oc8.sandbox import get_sandbox_driver
from oc8.sandbox.naming import container_name
from oc8.sandbox.reaper import RUN_LABEL, TENANT_LABEL
from oc8.sandbox.types import SandboxError, SandboxHandle, SandboxSpec, ScratchDir
from oc8.skills.files import SKILL_FILES_KEY, SkillFileError, skill_dir_name, skill_files
from oc8.skills.runtime import load_assigned_skills

if TYPE_CHECKING:
    from oc8.runtime.approval_resume import Decisions

logger = logging.getLogger(__name__)

#: Size of the run's `/workspace` scratch dir.
WORKSPACE_SCRATCH_MB = 4096
#: Size of the run's `/skills` scratch dir, which holds the assigned skills'
#: own files (references/, assets/, scripts/), read-only.
SKILLS_SCRATCH_MB: Final = 64
#: The most one skill's files may take; a bigger skill is left out of
#: `/skills` (its files stay readable through read_reference_file).
MAX_SKILL_BUNDLE_BYTES: Final = 16 * 1024 * 1024
#: Sandbox lifetime on top of the step budget (last output pass, workspace
#: save, provisioning and teardown).
LIFETIME_SLACK_S = 300


def _owner_uid() -> int:
    """The uid the shell runs as (``settings.sandbox_user``; the image's own
    user, root, when unset) -- the owner of its seeded workspace."""
    user = get_settings().sandbox_user
    return int(user.partition(":")[0]) if user else 0


def _owner_gid() -> int:
    user = get_settings().sandbox_user
    if not user:
        return 0
    uid, _, gid = user.partition(":")
    return int(gid or uid)


async def _skill_tree(
    db: AsyncSession,
    *,
    agent: m.Agent,
    tenant_id: uuid.UUID,
    pinned: Mapping[str, Any] | None = None,
) -> tuple[dict[str, bytes], dict[str, str]]:
    """The assigned skills' own files, keyed ``<dir>/<path in the skill>``,
    and where each seeded skill landed (version id -> ``/skills/<dir>``).

    A skill whose files cannot be read, or that is over
    `MAX_SKILL_BUNDLE_BYTES` or would overfill the scratch dir, is left out
    with a warning: it must not fail a run that is otherwise fine."""
    tree: dict[str, bytes] = {}
    paths: dict[str, str] = {}
    total = 0
    # `pinned`: the run's version, as /step's own load reads it -- so the
    # skills seeded here are the ones the prompt names.
    for skill in await load_assigned_skills(db, agent=agent, tenant_id=tenant_id, pinned=pinned):
        try:
            files = await skill_files(db, tenant_id=tenant_id, skill=skill)
        except (SkillFileError, OSError) as exc:
            logger.warning("skill %s: its files are left out of the run: %s", skill.name, exc)
            continue
        if not files:
            continue
        size = sum(len(content) for content in files.values())
        if size > MAX_SKILL_BUNDLE_BYTES or total + size > SKILLS_SCRATCH_MB * 1024 * 1024:
            logger.warning(
                "skill %s: its files (%d bytes) are too big for the run and are left out",
                skill.name,
                size,
            )
            continue
        base = skill_dir_name(skill)
        name, suffix = base, 2
        while any(path == f"/skills/{name}" for path in paths.values()):
            name, suffix = f"{base}_{suffix}", suffix + 1
        tree.update({f"{name}/{rel}": content for rel, content in files.items()})
        paths[str(skill.skill_version_id)] = f"/skills/{name}"
        total += size
    return tree, paths


def _seed_mode(name: str, is_dir: bool) -> int | None:
    """Skill files are read-only, their scripts runnable. The workspace keeps
    `pack_files`' own modes when it is owned by the shell's user
    (``settings.sandbox_user``); with no such user it is owned by root, and
    the image's own (non-root) user must still use it -- so it is open to
    every user: dirs 1777 (sticky, like /tmp), files 0666. The container is
    the run's own, so there is no one else to keep out."""
    parts = name.split("/")
    if parts[0] == "skills":
        if is_dir or (len(parts) > 2 and parts[2] == "scripts"):
            return 0o555
        return 0o444
    if not get_settings().sandbox_user:
        return 0o1777 if is_dir else 0o666
    return None


def _seed(
    workspace_files: Mapping[str, bytes] | None, skill_tree: Mapping[str, bytes]
) -> bytes | None:
    """One tar for the sandbox's seed: the workspace the previous leg left,
    and the skills' files under `/skills`."""
    if not skill_tree:
        return (
            pack_files(
                workspace_files,
                prefix="workspace",
                uid=_owner_uid(),
                gid=_owner_gid(),
                mode_for=_seed_mode,
            )
            if workspace_files
            else None
        )
    files = {f"workspace/{rel}": content for rel, content in (workspace_files or {}).items()}
    files.update({f"skills/{rel}": content for rel, content in skill_tree.items()})
    return pack_files(files, uid=_owner_uid(), gid=_owner_gid(), mode_for=_seed_mode)


# The shell's verdict -> the state its task lands in. Anything unknown is a
# failure, the same way the executor treats an unknown run status.
_TASK_STATE = {
    "done": "done",
    "failed": "failed",
    "waiting_for_approval": "waiting_for_approval",
    "waiting_for_input": "waiting_for_input",
    # Cancelled at a step boundary: the task did not finish, as the in-process
    # engine marks an interrupted run's task.
    "interrupted": "failed",
}


class DockerIsolatedRuntime:
    """Runs the agent loop inside a per-run container. Registered as
    ``oc8.agent-runtime-isolated``; an agent selects it via its runtime_ref, or a
    deployment routes every run through it with OC8_AGENT_ISOLATION=true."""

    async def execute(
        self,
        db: AsyncSession,
        *,
        agent: m.Agent,
        task_text: str,
        tenant_id: uuid.UUID,
        run_id: uuid.UUID | None = None,
        mcp_conn: m.McpConnection | None = None,
        parent_task_id: uuid.UUID | None = None,
        delegation_depth: int = 0,
        cancel_check: CancelCheck | None = None,
        inbox_check: InboxCheck | None = None,
        pre_decided: Decisions | None = None,
        originating_operator: str | None = None,
        # Accepted only to satisfy the RuntimeAdapter Protocol -- unused here
        # because the container never receives images through this call. It
        # reads them the same way it reads everything else about the run: off
        # `run_row.context["task_images"]`, which this method's own `ctx = dict(
        # run_row.context)` below already carries through untouched (only
        # `ctx["task"]` is overwritten). See internal_agent.py's `step()` for
        # where the container-side fetch/gate actually happens.
        task_images_raw: list[dict[str, str]] | None = None,
    ) -> RunResult:
        if run_id is None:
            raise SandboxError("isolated runtime requires a run id")

        # The container drives the run over the internal API and never creates
        # domain rows itself, so the control plane opens the Task here -- exactly
        # as the in-process engine does. Without it the run carries no task_id,
        # the approval the internal API raises carries none either, and
        # resolve_tool_approval can then never find the run to resume: an
        # approved action would strand the run in waiting_for_approval forever.
        run_row = await db.get(m.AgentRun, run_id)
        # The step budget the container is bounded by is the one of the version
        # this run is pinned to -- the same one /step enforces.
        pinned = await resolve_version(db, run_row, agent)
        pinned_definition = pinned["definition"]
        task = await open_run_task(
            db,
            agent=agent,
            task_text=task_text,
            tenant_id=tenant_id,
            parent_task_id=parent_task_id,
            delegation_depth=delegation_depth,
            # A resume leg continues the suspended leg's task; see open_run_task.
            resume_task_id=run_row.task_id if run_row is not None else None,
            # A rehearsal (test run) fires no plugin hook and stays off the board.
            rehearsal=is_rehearsal(run_row),
        )
        task_id = task.id

        # Budget gate (§15.4), the same one the in-process engine applies right
        # after opening the task -- and applied BEFORE a container is provisioned,
        # so a breaching tenant cannot spend on compute either. Returning here
        # leaves the session uncommitted on purpose: the executor commits the
        # freeze, the incident and the terminal transition together, exactly as it
        # does for an in-process run. (The mid-flight commit further down exists
        # only to unlock the run row for a container that is actually going to run.)
        budget = await check_budget(db, tenant_id=tenant_id, department_id=agent.department_id)
        if budget.hard_exceeded:
            record_budget_exceeded("hard")
            task.state = "budget_exceeded"
            await trigger_budget_hard_stop(db, tenant_id=tenant_id, breaching_agent=agent)
            await record_activity(
                db,
                tenant_id=tenant_id,
                agent_id=agent.id,
                status="warning",
                message=f"{agent.name} paused: token budget exceeded",
            )
            return RunResult(task_id, agent.id, "budget_exceeded", "Token budget exceeded.", [], 0)
        if budget.soft_exceeded:
            record_budget_exceeded("soft")
            await record_activity(
                db,
                tenant_id=tenant_id,
                agent_id=agent.id,
                status="warning",
                message=f"{agent.name} is approaching its token budget",
            )

        skill_tree, skill_paths = await _skill_tree(
            db, agent=agent, tenant_id=tenant_id, pinned=pinned
        )
        # The conversation's files, on the run's first leg only: a later leg
        # finds them in the workspace the leg before saved. Marked in the run
        # context, not read off a saved workspace -- a first leg may save none.
        inputs = InputFiles()
        if run_row is not None and not run_row.context.get(INPUT_SEEDED_KEY):
            inputs = await run_input_files(db, run=run_row)
        if run_row is not None:
            run_row.task_id = task_id
            ctx = dict(run_row.context)
            # Per leg: what THIS leg's container holds.
            if skill_paths:
                ctx[SKILL_FILES_KEY] = skill_paths
            else:
                ctx.pop(SKILL_FILES_KEY, None)
            # The container reads its instruction from the run context, so the
            # task_text the executor handed us has to land there -- on a resume
            # leg that text is the approval's focused resume instruction, not the
            # original task.
            ctx["task"] = task_text
            if not ctx.get(INPUT_SEEDED_KEY):
                ctx[INPUT_SEEDED_KEY] = True
                note = input_note(inputs)
                if note:
                    ctx["task"] = f"{task_text}\n\n{note}"
            # That text is already flattened (`chat.turn_context`): a later leg
            # of this run -- after an answered question or an offer -- must
            # take it as it is, not prepend the transcript to it a second time.
            ctx.pop("transcript_until", None)
            # Woken by the answer to the run's own ask_user: the leg before
            # parked on it, and the executor appended the answers to the task
            # text. A connected server's question is different -- its answer
            # finishes the held call inside the transcript (_finish_elicitation),
            # so that resume keeps it.
            answered_ask = (ctx.get("isolated_result") or {}).get(
                "status"
            ) == "waiting_for_input" and not ctx.get("pending_elicitation")
            if pre_decided or answered_ask:
                # A resume leg starts a fresh conversation, mirroring the
                # in-process engine (which simply runs again with the resume
                # instruction). Keeping the old transcript would replay a
                # dangling assistant tool_call -- the suspended call never got a
                # tool result -- which providers reject. After an answer it
                # would also never show the model the answer: the preamble,
                # built from the task text, only runs on an empty transcript.
                # What the agent looked at with view_images is not lost with
                # the old conversation: the newest few images -- in it, or
                # queued for its next step -- are shown again after the new
                # leg's resume instruction (the first /step of the leg).
                carried = carry_viewed_images(ctx.get("transcript") or [], ctx.get(PENDING_KEY))
                if carried:
                    ctx[CARRIED_KEY] = carried
                else:
                    ctx.pop(CARRIED_KEY, None)
                ctx["transcript"] = []
                ctx["steps"] = 0
                ctx.pop("isolated_result", None)
                # Images view_images queued for the old conversation would be
                # flushed into the new one, after no call of it.
                ctx.pop(PENDING_KEY, None)
                # And a fresh steps-left warning and same-tool streak, as the
                # in-process engine's new Harness has on every leg: the leg
                # before may have used both up.
                harness_state = ctx.get("harness")
                if isinstance(harness_state, dict):
                    ctx["harness"] = {
                        k: v
                        for k, v in harness_state.items()
                        if k not in ("steps_left_warned", "tool_streak", "empty_step_retried")
                    }
            run_row.context = ctx

        # Release the executor's lock on the agent_run row BEFORE the container
        # runs: the internal API updates that row (transcript, result) from its
        # own sessions, and would otherwise block on the executor's uncommitted
        # RUNNING transition for the whole run -- a deadlock (executor waits for
        # the container, the container waits for the row lock). Committing here
        # also expires the executor's `run`, so its post-run transition reloads
        # the fresh context the container wrote.
        await db.commit()
        # From here until the shell's first step the run view says "starting
        # the workspace" -- on a cold cluster that is minutes (a new node, an
        # image pull) with nothing else to show (oc8.runtime.start_phase).
        await set_start_phase(tenant_id, run_id, PROVISIONING, expect=(None, *START_PHASES))

        settings = get_settings()
        # A short-lived token scoped to EXACTLY this run. The container can call
        # the internal API only for this run, nothing else.
        token = get_identity_provider().mint(
            tenant_id=tenant_id,
            subject=f"agent:{agent.id}",
            role="agent_default",
            kind="agent",
            scopes=[f"run:{run_id}"],
        )
        # Whatever the previous leg left in /workspace (without output/): a
        # resume leg starts a fresh conversation, not a fresh workspace.
        workspace_files = await load_workspace(tenant_id=tenant_id, run_id=run_id)
        if inputs.files:
            workspace_files = {
                **(workspace_files or {}),
                **{f"{INPUT_SUBDIR}/{name}": raw for name, raw in inputs.files.items()},
            }
        step_budget_s = _max_steps(pinned_definition) * 60
        spec = SandboxSpec(
            image=settings.agent_runtime_image,
            name=container_name(agent.name, "shell", run_id),
            # Identity for the startup reaper; the name is only for humans.
            labels={RUN_LABEL: str(run_id), TENANT_LABEL: str(tenant_id)},
            # ONLY these three vars — no DB URL, no provider keys, no KEK.
            env={
                "OC8_INTERNAL_URL": settings.internal_base_url,
                "OC8_AGENT_TOKEN": token,
                "OC8_RUN_ID": str(run_id),
            },
            workdir="/app",
            command=["/opt/venv/bin/python", "-m", "oc8.isolated_shell"],
            network=settings.agent_runtime_network,
            network_disabled=False,  # must reach the control-plane internal API
            mem_limit=settings.agent_runtime_mem_limit,
            pids_limit=settings.agent_runtime_pids_limit,
            cpu_limit=settings.agent_runtime_cpu_limit,
            # The shell may reach the control plane's internal API
            # (settings.internal_base_url) and nothing else the driver can
            # fence off; web access goes through the approved web tools.
            egress="restricted",
            # `/workspace` is a scratch dir the driver provides, with no host
            # directory behind it, so the sandbox runs the same on any node.
            # Anything written under /workspace/output/ is read out of the
            # sandbox while the leg runs and once more before teardown
            # (oc8.runtime.workspace.run_output_sandbox), and stored as
            # FileAttachment rows. No seed: the shell's only credential is the
            # run token in its env.
            # `/skills` holds the assigned skills' own files, read-only, so
            # the shell can run a skill's scripts; only when there are any.
            scratch=(
                ScratchDir("/workspace", WORKSPACE_SCRATCH_MB),
                *((ScratchDir("/skills", SKILLS_SCRATCH_MB),) if skill_tree else ()),
            ),
            seed=_seed(workspace_files, skill_tree),
            # The step budget the wait below allows, plus slack for the last
            # output pass and the workspace save: past it the sandbox may be
            # reaped whatever the run says.
            max_lifetime_s=step_budget_s + LIFETIME_SLACK_S,
            user=settings.sandbox_user or None,
        )
        driver = get_sandbox_driver()
        handle: SandboxHandle | None = None
        try:
            handle = await driver.provision(spec)
            logger.info("run %s: isolated container %s started", run_id, handle.container_id[:12])
            # Only from "provisioning": the shell may already have taken its
            # first step, which cleared it.
            await set_start_phase(tenant_id, run_id, STARTING, expect=(PROVISIONING,))
            # The bound on the WORK, and the only thing that ends a wedged
            # container: one that never exits ends here and is torn down by the
            # finally below, whether wait raises (docker-py's ReadTimeout on the
            # request timeout) or returns non-zero. Nothing else catches it --
            # while this waits the run keeps beating, and rightly so: it IS being
            # executed, and since 2026-08-02 the worker keeps its queue claim for
            # the same reason. The run ROW is then closed by the reconciler /
            # the reclaim one ABANDONED_AFTER later.
            # Note the size: _max_steps(agent) * 60 is a minute a step (this
            # agent's own override if it has one, else settings.agent_max_steps),
            # while a single step's model call alone is allowed 180s. It is a cap
            # on how long an agent may work, not a liveness guess -- must track
            # the SAME per-agent budget internal_agent.py's /step endpoint
            # enforces, or a raised per-agent override would still get killed by
            # a wall-clock timeout sized for the framework default.
            async with run_output_sandbox(run_id, tenant_id, spec, driver, handle):
                try:
                    code = await driver.wait(handle, timeout_s=float(step_budget_s))
                finally:
                    # Before the last output pass and teardown, whatever the
                    # outcome: the next leg resumes from this workspace.
                    await save_workspace(driver, handle, tenant_id=tenant_id, run_id=run_id)
                if code != 0:
                    logs = await driver.logs(handle)
                    logger.warning(
                        "run %s: isolated container exited %s\n%s", run_id, code, logs[-800:]
                    )
        finally:
            if handle is not None:
                await driver.teardown(handle)
            # The mid-flight commit above ended the transaction that carried the
            # transaction-local tenant GUC (tenant_session pins it with
            # set_config('app.tenant_id', ..., is_local=true)). Without re-binding
            # it, every subsequent statement on this session runs unbound, and RLS
            # on agent_run casts the empty setting to `""` and aborts with
            # `invalid input syntax for type uuid`. In the `finally` (not after
            # the `try`) on purpose: a `provision`/`wait` failure (e.g. a flaky
            # provisioner request) propagates out of this block as an exception,
            # and the executor's own handler catches it and immediately writes
            # `{"error": ...}` onto THIS SAME session -- unbound, that write
            # itself crashed with the UUID error above, so the real error was
            # never recorded and the run sat in "running" for the full
            # reconciler window instead of failing with a clear message.
            # Rebinding here, before the exception leaves this function, covers
            # both the success path and every failure path in one place.
            await db.execute(
                text("SELECT set_config('app.tenant_id', :tid, true)"),
                {"tid": str(tenant_id)},
            )
            # A leg that never reached its first step (a failed provision, a
            # shell that died booting) must not leave the run "starting".
            await clear_start_phase(tenant_id, run_id)

        fresh = await db.get(m.AgentRun, run_id)
        if fresh is not None:
            # The container wrote the verdict in its OWN transaction; refresh this
            # session's cached copy so we read the committed context. Refresh (an
            # async reload) rather than expire_all(): the latter would also expire
            # the executor's live `agent`, whose next attribute read (in
            # publish_agent_status) would then lazy-load in a sync context and
            # raise MissingGreenlet.
            await db.refresh(fresh)
        result = (fresh.context.get("isolated_result") if fresh is not None else None) or {}
        status = str(result.get("status", "failed"))
        # Carry the verdict onto the task too, so the office view and any
        # delegation waiting on this task see the same outcome the run does.
        task_row = await db.get(m.Task, task_id)
        if task_row is not None:
            task_row.state = _TASK_STATE.get(status, "failed")
        # Sub-runs the container delegated (§7). /tool cannot publish them -- it
        # only records them -- so they must ride out on the RunResult for the
        # executor to publish after it commits. Dropping them here would create a
        # queued run nothing ever picks up: a silently lost delegation.
        pending_raw = (fresh.context.get("pending_runs", []) if fresh is not None else []) or []
        # Same reasoning as pending_raw above: /tool (internal_agent.py) already
        # wrote every render_component call onto run.context as it happened --
        # this is the one place that copy makes it onto the RunResult the
        # executor's merge_context() persists. Omitting it here previously
        # meant the RunResult's empty default silently overwrote the real,
        # already-durable list with `[]` at the run's own terminal commit.
        rendered_components = (
            fresh.context.get("rendered_components", []) if fresh is not None else []
        ) or []
        # Same reasoning as rendered_components above: /tool already wrote every
        # todo_write call onto run.context (whole-list-replace, see internal_agent
        # .py's `ctx["todos"] = control.todos`) -- this is the one place that
        # copy makes it onto the RunResult the executor's merge_context() persists.
        todos = (fresh.context.get("todos", []) if fresh is not None else []) or []
        # Same reasoning as todos / rendered_components: /step and /tool already
        # wrote every stepTimings entry onto run.context -- this is the one place
        # that copy makes it onto the RunResult the executor's merge_context()
        # persists. Omitting it here lets RunResult's empty default wipe the
        # already-durable list at the run's own terminal commit.
        step_timings = (fresh.context.get("stepTimings", []) if fresh is not None else []) or []
        return RunResult(
            task_id=task_id,
            agent_id=agent.id,
            status=status,
            output=str(result.get("output", "")),
            # A structured ask_user's questions, in their own verdict field
            # (internal_agent.py / mcp_gateway.py write it beside `output`).
            pending_questions=(
                list(result["questions"]) if isinstance(result.get("questions"), list) else None
            ),
            steps=int((fresh.context.get("steps", 0)) if fresh is not None else 0),
            pending_runs=[uuid.UUID(str(r)) for r in pending_raw],
            rendered_components=list(rendered_components),
            todos=list(todos),
            step_timings=list(step_timings),
        )
