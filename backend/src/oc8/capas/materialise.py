"""Turn a plugin's manifest data into domain rows (§13).

`skill`, `flow_template` and `tool_pack` plugins carry no code -- they are data
that has to become a Skill, a Flow, or MCP connections before anything can use
them. `agent_template` capas may also ship `skills/` (merged into `skill_pack`
by discovery); those skills materialise here on enable the same way.
`department_template` has done agents since B2 via an explicit
`instantiate_department`; skill/flow/tool_pack materialise on **enable** instead,
because they have nothing to name or place and enable is where consent already
happens.

Three rules hold across all of them:

* **Idempotent.** Re-enabling (after a permission change, say) must not create a
  second copy. An enable after an upgrade brings a shipped skill's content up
  to date -- unless an admin customised it (`oc8.skills.shipped`).
* **Per tenant.** Rows are written for the enabling tenant only.
* **Non-destructive.** Disabling a plugin does NOT delete what it created.
  Toggling a plugin off must not silently destroy work built on top of it;
  removal is a separate, deliberate act.

A malformed data block is logged and skipped rather than raised: the enable
itself is what the operator asked for, and leaving them with a half-enabled
plugin because one guardrail string was wrong helps nobody.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.capas.manifest import Manifest, SkillTemplateSpec, ToolPackConnection
from oc8.connections.tool_connection import without_reserved
from oc8.skills.schema import SkillDefinitionError, parse_definition
from oc8.skills.shipped import artifact_hash, is_customized, record_shipped, sync_shipped_skill

logger = logging.getLogger(__name__)


def _slugify(value: str) -> str:
    out = "".join(ch.lower() if ch.isalnum() else "-" for ch in value).strip("-")
    while "--" in out:
        out = out.replace("--", "-")
    return out or "item"


async def _materialise_skill(db: AsyncSession, *, tenant_id: uuid.UUID, manifest: Manifest) -> None:
    """Every skill the plugin ships -- one, or a whole set.

    Iterated rather than singular because a standard set for a company is one
    decision, not one per skill. Each is created independently, so a set that
    grows in a later version delivers only what is new.
    """
    specs = list(manifest.skill_pack.skills) if manifest.skill_pack else []
    if manifest.skill_template is not None:
        specs.append(manifest.skill_template)
    for spec in specs:
        await _materialise_one_skill(db, tenant_id=tenant_id, manifest=manifest, spec=spec)


async def _renamed_from(
    db: AsyncSession, *, tenant_id: uuid.UUID, manifest: Manifest, spec: SkillTemplateSpec
) -> m.Skill | None:
    """This plugin's own skill under one of `spec.previous_names`, renamed to
    the current name -- unless an admin customised it, in which case it keeps
    the name they knew it by along with the rest of their edit.

    Only a row this plugin shipped qualifies: one an admin wrote under the old
    name was never this skill.
    """
    if not spec.previous_names:
        return None
    for old_name in spec.previous_names:
        skill = (
            await db.execute(
                select(m.Skill).where(
                    m.Skill.tenant_id == tenant_id,
                    m.Skill.name == old_name,
                    m.Skill.origin == "store",
                    m.Skill.author == manifest.name,
                )
            )
        ).scalar_one_or_none()
        if skill is None:
            continue
        if not is_customized(skill):
            skill.name = spec.name
            await db.flush()
        return skill
    return None


async def _materialise_one_skill(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    manifest: Manifest,
    spec: SkillTemplateSpec,
) -> None:
    definition: dict[str, Any] = {
        "schema_version": 1,
        "slug": _slugify(spec.name),
        "version": manifest.version,
        "instruction": spec.instruction.strip(),
        "requires": {"tools": list(spec.requires_tools), "kbs": list(spec.requires_kbs)},
        "guardrails": list(spec.guardrails),
        "presentation": {
            "tools": list(spec.requires_tools),
            "knowledge": list(spec.requires_kbs),
            "guardrails": list(spec.guardrails),
        },
        # capa_name/skill_subpath, self-sufficient for agent/control_tools.py's
        # read_reference_file to resolve at runtime via
        # capas.discovery.find_plugin(capa_name).path -- None when this skill
        # has no on-disk directory to serve from (spec.reference_root's own
        # docstring explains the three cases).
        "reference_root": (
            f"{manifest.name}/{spec.reference_root}".rstrip("/")
            if spec.reference_root is not None
            else None
        ),
    }
    if spec.auto_assign:
        # Only when set: a key every shipped skill gained would read as new
        # content and give each of them a new version on the next enable.
        definition["auto_assign"] = True
    if spec.source_id:
        definition["source_id"] = spec.source_id
    if spec.requires_runtime:
        definition["requires_runtime"] = list(spec.requires_runtime)
    try:
        parse_definition(definition)
    except SkillDefinitionError as exc:
        logger.warning("plugin %s ships an unusable skill, skipped: %s", manifest.name, exc)
        return

    existing = (
        await db.execute(
            select(m.Skill).where(m.Skill.tenant_id == tenant_id, m.Skill.name == spec.name)
        )
    ).scalar_one_or_none()
    if existing is None:
        existing = await _renamed_from(db, tenant_id=tenant_id, manifest=manifest, spec=spec)
    if existing is not None:
        # Only this plugin's own skill follows its updates -- one an admin
        # authored under the same name was never shipped. A customised one
        # keeps the admin's edit (oc8.skills.shipped).
        if existing.origin == "store" and existing.author == manifest.name:
            await sync_shipped_skill(
                db,
                existing,
                definition=definition,
                semver=manifest.version,
                description=spec.description,
                category=spec.category or None,
            )
        return

    skill = m.Skill(
        tenant_id=tenant_id,
        name=spec.name,
        category=spec.category or None,
        description=spec.description,
        author=manifest.name,
        origin="store",
        trust_level=manifest.trust,
    )
    db.add(skill)
    await db.flush()
    version = m.SkillVersion(
        tenant_id=tenant_id,
        skill_id=skill.id,
        semver=manifest.version,
        definition=definition,
        artifact_hash=artifact_hash(definition),
    )
    db.add(version)
    await db.flush()
    skill.current_version_id = version.id
    record_shipped(skill, version.id)
    await db.flush()


async def _materialise_flow(db: AsyncSession, *, tenant_id: uuid.UUID, manifest: Manifest) -> None:
    spec = manifest.flow_template
    if spec is None:
        return
    # A plugin ships no agents or departments of its own to point a stage at, so
    # its template may hold handoff stages only.
    if any(stage.get("kind", "handoff") != "handoff" for stage in spec.spec.get("stages", [])):
        logger.warning(
            "plugin %s ships a flow template with a non-handoff stage; "
            "plugin flow templates hold handoff stages only, skipped",
            manifest.name,
        )
        return
    existing = (
        await db.execute(
            select(m.Flow).where(m.Flow.tenant_id == tenant_id, m.Flow.name == spec.name)
        )
    ).scalar_one_or_none()
    if existing is not None:
        return

    flow = m.Flow(tenant_id=tenant_id, name=spec.name)
    db.add(flow)
    await db.flush()
    version = m.FlowVersion(
        tenant_id=tenant_id,
        flow_id=flow.id,
        semver=manifest.version,
        spec=dict(spec.spec),
        artifact_hash=artifact_hash(spec.spec),
        # A plugin ships no departments of its own, so its flow has no owning
        # department: only tenant-wide `flow:manage` / `flow:view` holders
        # reach it (`oc8.authz.flow_access`) until somebody republishes it
        # into one.
        department_id=None,
    )
    db.add(version)
    await db.flush()
    flow.current_version_id = version.id
    await db.flush()


#: Parts of a connection's config that are DECLARED by the manifest and never
#: chosen by an operator: the neutral seams -- how a call's value and its record
#: are read, which of its tools reach a person, and which calls do more than
#: their name says (`agent.bulk_calls`). Everything else -- the
#: command, the URL, the database, the credentials -- is the operator's, and a
#: plugin upgrade must not touch it. One exception: a launch still exactly as
#: an earlier version shipped it, with the `PYTHONPATH` that belongs to it
#: (`_refresh_declared_seams`).
DECLARED_SEAMS = (
    "focus_spec",
    "value_spec",
    "outward_tools",
    "outward_skip_spec",
    "tool_notes",
    "bulk_tools",
    "linked_deletes",
)

#: How a stdio bridge is started: its command and arguments.
Launch = tuple[str, tuple[str, ...]]


#: Where `python -m <bridge>` finds a bridge that a capa ships itself: part of
#: how it is started, though it sits in `env` beside the operator's values.
PYTHON_PATH = "PYTHONPATH"


def _python_path(config: dict[str, Any]) -> str:
    env = config.get("env")
    value = env.get(PYTHON_PATH) if isinstance(env, dict) else None
    return value if isinstance(value, str) else ""


def merged_python_path(declared: str, config: dict[str, Any]) -> str:
    """`declared` first, then the entries the row's `config` has beyond it.
    Those stay because they are the operator's, but behind: the bridge has to
    be the capa's own."""
    own = [p for p in _python_path(config).split(":") if p and p not in declared.split(":")]
    return ":".join([declared, *own])


def _with_python_path(config: dict[str, Any], declared: str) -> dict[str, Any]:
    env = config.get("env")
    return {
        **config,
        "env": {
            **(env if isinstance(env, dict) else {}),
            PYTHON_PATH: merged_python_path(declared, config),
        },
    }


def launch_of(config: Any) -> Launch | None:
    if not isinstance(config, dict) or not isinstance(config.get("command"), str):
        return None
    args = config.get("args")
    if not isinstance(args, list):
        return None
    return (config["command"], tuple(str(a) for a in args))


def _launches_shipped(manifest: Any) -> dict[str, set[Launch]]:
    """The launches a stored manifest declared, per connection key: its tool
    pack's own, and its setup form's, which writes its launch onto the row."""
    found: dict[str, set[Launch]] = {}
    if not isinstance(manifest, dict):
        return found
    pack = manifest.get("tool_pack")
    for conn in pack.get("connections", []) if isinstance(pack, dict) else []:
        if isinstance(conn, dict) and (launch := launch_of(conn.get("config"))) is not None:
            found.setdefault(str(conn.get("key", "default")), set()).add(launch)
    setup = manifest.get("setup")
    mcp = setup.get("mcp") if isinstance(setup, dict) else None
    if isinstance(mcp, dict) and (launch := launch_of(mcp)) is not None:
        found.setdefault(str(mcp.get("connection_key", "default")), set()).add(launch)
    return found


async def _earlier_launches(db: AsyncSession, version: m.CapaVersion) -> dict[str, set[Launch]]:
    """Every launch an earlier version of `version`'s capa shipped, per
    connection key, as this tenant installed them."""
    manifests = (
        await db.execute(
            select(m.CapaVersion.manifest).where(
                m.CapaVersion.capa_id == version.capa_id, m.CapaVersion.id != version.id
            )
        )
    ).scalars()
    found: dict[str, set[Launch]] = {}
    for manifest in manifests:
        for key, launches in _launches_shipped(manifest).items():
            found.setdefault(key, set()).update(launches)
    return found


def _owned_by(row: m.McpConnection, *, plugin: str, key: str) -> bool:
    """Whether `row` is this plugin's connection `key`, by the markers
    `unbound_connection` and the setup form stamp on it. A connection of
    another capa, or one an operator made, may share its name; an update
    must never write onto it."""
    config = row.config if isinstance(row.config, dict) else {}
    return config.get("_plugin_name") == plugin and config.get("_connection_key") == key


def _refresh_declared_seams(
    existing: m.McpConnection,
    conn: ToolPackConnection,
    shipped_launches: frozenset[Launch] | set[Launch] = frozenset(),
    *,
    plugin: str = "",
) -> None:
    """Carry a manifest's own declarations onto a connection already installed.

    Without this a connection is frozen at the version that created it: adding
    an entity to `focus_spec` fixes nothing for the tenant that already has the
    plugin, and the fix appears to do nothing at all. That is not a hypothetical
    -- a missing label is exactly why a live log stayed blank for a whole run.

    The launch (`command`, `args`) is the operator's, with one exception: a
    row still started exactly as an earlier version of this capa shipped it
    (`shipped_launches`) was never chosen by anyone, and takes the new one
    -- and only when the row is `plugin`'s own (`_owned_by`). A pinned
    bridge version reaches installed connections that way.

    The declared `PYTHONPATH` moves in the same step: without it the new
    launch may not find its bridge. Every other env value stays. A row already
    on the new launch but with no `PYTHONPATH` at all gets it too: an oc8 that
    did not know this yet updated the command alone, and the bridge cannot
    start like that.
    """
    config = dict(existing.config or {})
    declared = dict(conn.config)
    changed = False
    for key in DECLARED_SEAMS:
        if key in declared and config.get(key) != declared[key]:
            config[key] = declared[key]
            changed = True
    new_launch = launch_of(declared)
    old_launch = launch_of(config)
    if (
        plugin
        and _owned_by(existing, plugin=plugin, key=conn.key)
        and new_launch is not None
        and old_launch is not None
    ):
        python_path = _python_path(declared)
        moves = old_launch != new_launch and old_launch in shipped_launches
        incomplete = old_launch == new_launch and not _python_path(config)
        if moves:
            config["command"], config["args"] = new_launch[0], list(new_launch[1])
            changed = True
        if python_path and (moves or incomplete):
            config = _with_python_path(config, python_path)
            changed = True
    if changed:
        existing.config = config
    scopes = conn.scopes if isinstance(conn.scopes, dict) else list(conn.scopes)
    if existing.scopes != scopes:
        existing.scopes = scopes


async def _materialise_tool_pack(
    db: AsyncSession, *, tenant_id: uuid.UUID, manifest: Manifest, version: m.CapaVersion
) -> None:
    spec = manifest.tool_pack
    if spec is None:
        return
    shipped = await _earlier_launches(db, version)
    for conn in spec.connections:
        # MANY, not one: the setup form creates a connection per department, so
        # the same plugin legitimately has several rows under one name. Reading
        # this as one-or-none crashed the whole enable as soon as a second
        # department was set up -- and every one of them needs the refresh.
        #
        # By name OR by the plugin's markers: a connection can be renamed, and
        # is this plugin's all the same.
        rows = (
            (
                await db.execute(
                    select(m.McpConnection).where(
                        m.McpConnection.tenant_id == tenant_id,
                        or_(
                            m.McpConnection.name == conn.name,
                            and_(
                                m.McpConnection.config["_plugin_name"].astext == manifest.name,
                                m.McpConnection.config["_connection_key"].astext == conn.key,
                            ),
                        ),
                    )
                )
            )
            .scalars()
            .all()
        )
        for row in rows:
            if _owned_by(row, plugin=manifest.name, key=conn.key):
                _refresh_declared_seams(
                    row, conn, shipped.get(conn.key, set()), plugin=manifest.name
                )
        # Only the name counts here: departments and agents name the tool by
        # it, so a renamed row does not stand in for the tool's own.
        if not any(row.name == conn.name for row in rows):
            db.add(unbound_connection(tenant_id=tenant_id, manifest=manifest, conn=conn))
    await db.flush()


def unbound_connection(
    *, tenant_id: uuid.UUID, manifest: Manifest, conn: ToolPackConnection
) -> m.McpConnection:
    """The department-less connection a tool pack's manifest describes, before
    any setup form gave it a department or an identity."""
    config = without_reserved(dict(conn.config))
    config["_plugin_name"] = manifest.name
    config["_connection_key"] = conn.key
    return m.McpConnection(
        tenant_id=tenant_id,
        name=conn.name,
        server_url=conn.server_url,
        transport=conn.transport,
        scopes=conn.scopes if isinstance(conn.scopes, dict) else list(conn.scopes),
        config=config,
        # Created UNCONNECTED and unhealthy-unknown on purpose: a manifest may
        # describe a server, but only an operator running the connection test
        # may declare it reachable.
        connected=False,
        health={},
    )


async def materialise_plugin_data(
    db: AsyncSession, *, tenant_id: uuid.UUID, version: m.CapaVersion
) -> None:
    """Write the domain rows a data-only plugin describes. Add/flush only --
    the caller owns the commit. Never raises for bad plugin data."""
    try:
        manifest = Manifest.model_validate(version.manifest)
    except Exception:
        logger.exception("plugin version %s has an unreadable manifest", version.id)
        return
    await _materialise_skill(db, tenant_id=tenant_id, manifest=manifest)
    await _materialise_flow(db, tenant_id=tenant_id, manifest=manifest)
    await _materialise_tool_pack(db, tenant_id=tenant_id, manifest=manifest, version=version)
