"""Plugin install/instantiate service (generalizes the agent-module service)."""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from typing import TYPE_CHECKING, Any, cast

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import Version
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8.agents.hire import (
    create_hire_request,
    hire_is_gated,
    initial_status,
    require_hire_approval,
)
from oc8.agents.versioning import publish_version
from oc8.capas.discovery import DiscoveredPlugin, find_plugin
from oc8.capas.manifest import (
    Manifest,
    ManifestError,
    PluginSetupSpec,
    SetupFieldSpec,
    check_connection_names,
    check_manifest_limits,
    field_shown,
    parse_manifest,
    server_address_problem,
)
from oc8.capas.registry import enabled_capability_registry
from oc8.connections.blocked import keep_blocked
from oc8.constants import CORE_VERSION
from oc8.data_rights.systems import claim_capa_names, withdraw_for_new_version
from oc8.departments.frames import fit_narrowing_to_frame, typed_frame
from oc8.departments.personal import (
    PersonalFrameViolation,
    enforce_personal_narrowing,
    ensure_personal_capacity,
)
from oc8.departments.repo import live_department
from oc8.guardrails.assignment import without_logins
from oc8.guardrails.model import GuardrailSet
from oc8.guardrails.save import copy_rules, start_template_rules
from oc8.models import (
    Agent,
    AgentToolAccess,
    Capa,
    CapaInstallation,
    CapaVersion,
    Department,
    MemoryStore,
    Skill,
    SkillAssignment,
    Trigger,
)
from oc8.models.core import DEPARTMENT_KIND_PERSONAL
from oc8.triggers.service import (
    SETTINGS_INCOMPLETE,
    InvalidTriggerConfig,
    TriggerSettingsRefused,
    settings_refusal,
)
from oc8.triggers.service import create_trigger as create_trigger_row

if TYPE_CHECKING:
    from oc8.auth import Principal
    from oc8.departments.personal_hire import HireBinding

__all__ = [
    "CoreCompatError",
    "DependencyError",
    "DuplicateVersionError",
    "ManifestError",
    "MissingDependencyError",
    "PluginError",
    "SetupValidationError",
    "blank_hidden_setup_values",
    "install_plugin",
    "install_with_dependencies",
    "instantiate_agent",
    "instantiate_department",
    "validate_setup_values",
]


class PluginError(ValueError):
    pass


class DependencyError(PluginError):
    pass


class DuplicateVersionError(PluginError):
    pass


class CoreCompatError(PluginError):
    pass


class MissingDependencyError(PluginError):
    """A `plugin_depends` entry named a plugin that isn't on disk."""


class HireSettingsRefused(PluginError):
    """The settings a hire names for a template's trigger are not ones the
    trigger takes. Routes answer 422: the request is wrong, not the template."""


class SetupValidationError(PluginError):
    """One of `configure_plugin`'s three request-shape checks failed."""


def validate_setup_values(
    setup: PluginSetupSpec, fields: dict[str, SetupFieldSpec], values: dict[str, str]
) -> None:
    """The three checks `configure_plugin` (api/v1/capas.py) runs against a
    submitted setup form before touching anything stateful: every submitted
    key is declared, every required field has a value, and any declared
    `any_of` credential-set alternative is satisfied by at least one group.
    Pulled out so the Copilot gateway's `capa.configure` operation (secret-
    blind, no MCP connection support) can run the identical validation the
    REST route does, instead of drifting from it.
    """
    unknown = sorted(set(values) - set(fields))
    if unknown:
        raise SetupValidationError(f"unknown setup fields: {', '.join(unknown)}")
    for field in setup.fields:
        if not field_shown(field, values, setup.fields):
            continue
        if field.required and not values.get(field.key, field.default).strip():
            raise SetupValidationError(f"setup field {field.key!r} is required")
    for alternative in setup.validation.any_of:
        unknown_fields = sorted(set(alternative) - set(fields))
        if unknown_fields:
            raise SetupValidationError(
                f"setup validation references unknown fields: {', '.join(unknown_fields)}"
            )
    if setup.validation.any_of and not any(
        all(values.get(key, fields[key].default).strip() for key in alternative)
        for alternative in setup.validation.any_of
    ):
        alternatives = " or ".join(" + ".join(group) for group in setup.validation.any_of)
        raise SetupValidationError(f"provide one complete credential set: {alternatives}")


def blank_hidden_setup_values(setup: PluginSetupSpec, values: dict[str, str]) -> dict[str, str]:
    """`values` with the value of every hidden field (`shown_when`) emptied, so
    it is neither stored, nor mapped, nor handed to a validator."""
    hidden = {f.key for f in setup.fields if not field_shown(f, values, setup.fields)}
    return {key: "" if key in hidden else value for key, value in values.items()}


def _artifact_hash(manifest: Manifest) -> bytes:
    canonical = json.dumps(manifest.model_dump(mode="json"), sort_keys=True).encode()
    return hashlib.sha256(canonical).digest()


async def _load_installation_config(db: AsyncSession, *, capa_id: uuid.UUID) -> dict[str, str]:
    """The tenant-submitted, non-secret setup values for this capa, if any
    setup was ever run -- the same dict `_configure_without_connection`
    (api/v1/capas.py) writes to. `{}` both when no CapaInstallation row
    exists yet (every pre-existing hand-built test fixture, and any capa
    hired before ever being enabled+configured) and when one exists with an
    empty config -- both mean "no substitution values available", handled
    identically by `_substitute_template_values` leaving every token as-is."""
    installation = (
        await db.execute(select(CapaInstallation).where(CapaInstallation.capa_id == capa_id))
    ).scalar_one_or_none()
    return dict(installation.config) if installation is not None else {}


#: The template's setup values a hire substitutes; part of what a member is
#: shown before a personal hire (`departments.personal_hire.hire_offer`).
load_installation_config = _load_installation_config


def _check_core_compat(spec: str) -> None:
    if not spec:
        return
    try:
        if Version(CORE_VERSION) not in SpecifierSet(spec):
            raise CoreCompatError(f"core {CORE_VERSION} does not satisfy core_compat {spec!r}")
    except InvalidSpecifier as exc:
        raise CoreCompatError(f"invalid core_compat {spec!r}: {exc}") from exc


#: Hard ceiling on how many copies one template agent may become. A setup
#: form can offer a smaller range; it cannot hire past this.
MAX_TEMPLATE_REPEAT = 32


def _repeat_count(raw: str, key: str) -> int:
    text = raw.strip()
    if not text:
        return 1
    try:
        count = int(text)
    except ValueError as exc:
        raise PluginError(f"setup field {key!r} must be a whole number, got {raw!r}") from exc
    if count < 1 or count > MAX_TEMPLATE_REPEAT:
        raise PluginError(
            f"setup field {key!r} must be between 1 and {MAX_TEMPLATE_REPEAT}, got {count}"
        )
    return count


def _with_copy_index(value: object, index: int) -> object:
    token = str(index)
    if isinstance(value, str):
        return value.replace("{{n}}", token)
    if isinstance(value, dict):
        return {key: _with_copy_index(item, index) for key, item in value.items()}
    if isinstance(value, list):
        return [_with_copy_index(item, index) for item in value]
    return value


def _expand_agent_defs(
    agent_defs: list[dict[str, Any]], config: dict[str, str]
) -> list[dict[str, Any]]:
    """One template row becomes `repeat_from_setup` copies.

    A blank or missing setup value means one copy. The first copy keeps
    `is_team_lead`. Later copies report to that first copy when the template
    itself was the lead and named nobody else. `{{n}}` is the copy index.
    """
    expanded: list[dict[str, Any]] = []
    for agent in agent_defs:
        key = str(agent.get("repeat_from_setup") or "").strip()
        count = _repeat_count(str(config.get(key, "") if key else ""), key) if key else 1
        first_name = ""
        for index in range(1, count + 1):
            copy = dict(cast(dict[str, Any], _with_copy_index(agent, index)))
            template_name = str(agent.get("name") or "")
            if "{{n}}" in template_name:
                copy["name"] = template_name.replace("{{n}}", str(index))
            elif count > 1:
                copy["name"] = f"{template_name} {index}"
            else:
                copy["name"] = template_name
            if index == 1:
                first_name = str(copy["name"])
                copy["is_team_lead"] = bool(agent.get("is_team_lead", False))
            else:
                copy["is_team_lead"] = False
                if agent.get("is_team_lead") and not agent.get("reports_to"):
                    copy["reports_to"] = first_name
            expanded.append(copy)
    return expanded


async def _runtime_ref_for_template(
    db: AsyncSession, *, tenant_id: uuid.UUID, plugin_name: str
) -> str:
    """The installed, enabled runtime capa id a template agent named."""
    plugin = (
        await db.execute(select(Capa).where(Capa.tenant_id == tenant_id, Capa.name == plugin_name))
    ).scalar_one_or_none()
    if plugin is None or plugin.type != "runtime_adapter":
        raise PluginError(f"runtime {plugin_name!r} is not an installed runtime")
    installation = (
        await db.execute(
            select(CapaInstallation).where(
                CapaInstallation.tenant_id == tenant_id,
                CapaInstallation.capa_id == plugin.id,
            )
        )
    ).scalar_one_or_none()
    if installation is None or installation.status != "enabled":
        raise PluginError(f"runtime {plugin_name!r} is not enabled")
    return str(plugin.id)


def _substitute_template_values(text: str, config: dict[str, str]) -> str:
    """Replace {{key}} tokens in `text` with config[key]. A token with no
    matching key is left as-is -- hiring with no setup run yet (every
    pre-existing template) must keep behaving exactly as it does today."""

    def _sub(match: re.Match[str]) -> str:
        key = match.group(1)
        return config.get(key, match.group(0))

    return re.sub(r"\{\{(\w+)\}\}", _sub, text)


async def install_plugin(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    manifest_data: dict[str, object],
    author: str = "",
    origin: str = "local",
    trust_level: str | None = None,
    principal: Principal | None = None,
    confirmed: Collection[str] = (),
) -> CapaVersion:
    """`principal`: who installs it, for the audit of what that withdraws.
    `confirmed`: names whose rules that person says are meant for the capa's
    connections (`data_rights.lost_names`)."""
    manifest = parse_manifest(manifest_data)
    check_manifest_limits(manifest)
    _check_core_compat(manifest.core_compat)
    if (problem := server_address_problem(manifest)) is not None:
        raise PluginError(problem)
    # Asked of the database, per install: what is enabled right now is the only
    # thing that can satisfy a dependency, and it outlives this process.
    missing = (await enabled_capability_registry(db)).missing(manifest.depends)
    if missing:
        raise DependencyError(f"unmet capabilities: {missing}")

    effective_trust = trust_level or manifest.trust
    shipped = find_plugin(manifest.name)
    if shipped is not None and (origin == "custom" or not _is_manifest_of(shipped, manifest)):
        # A connection is classified, and its releases are kept, by the shipped
        # plugin of its capa's name (`resolve_tool_pack_connection`), so any
        # other manifest under that name would be trusted as someone else's.
        raise PluginError(f"{manifest.name!r} is the name of a shipped capa; choose another name")
    plugin = (
        await db.execute(
            select(Capa).where(Capa.tenant_id == tenant_id, Capa.name == manifest.name)
        )
    ).scalar_one_or_none()
    if plugin is not None and (origin == "custom") != (plugin.origin == "custom"):
        raise PluginError(f"{manifest.name!r} is already installed from elsewhere")
    current = (
        await db.get(CapaVersion, plugin.current_version_id)
        if plugin is not None and plugin.current_version_id
        else None
    )
    try:
        before = parse_manifest(current.manifest) if current is not None else None
    except ManifestError:
        before = None  # no name to keep in one that cannot be read
    check_connection_names(manifest, before=before)
    await claim_capa_names(
        db,
        tenant_id=tenant_id,
        capa=manifest.name,
        manifest=manifest.model_dump(mode="json"),
        principal=principal,
        confirmed=confirmed,
    )
    if plugin is None:
        plugin = Capa(
            tenant_id=tenant_id,
            name=manifest.name,
            type=manifest.type,
            author=author,
            origin=origin,
            trust_level=effective_trust,
            core_compat=manifest.core_compat,
        )
        db.add(plugin)
        await db.flush()

    dup = (
        await db.execute(
            select(CapaVersion).where(
                CapaVersion.capa_id == plugin.id,
                CapaVersion.semver == manifest.version,
            )
        )
    ).scalar_one_or_none()
    if dup is not None:
        raise DuplicateVersionError(f"{manifest.name}@{manifest.version} already installed")

    version = CapaVersion(tenant_id=tenant_id, capa_id=plugin.id, semver=manifest.version)
    _fill_version(version, manifest)
    if shipped is None and current is not None:
        await withdraw_for_new_version(
            db,
            tenant_id=tenant_id,
            principal=principal,
            before=current.manifest,
            after=version.manifest,
        )
    db.add(version)
    await db.flush()
    plugin.current_version_id = version.id
    await db.flush()
    await keep_blocked(db, tenant_id)
    return version


def _is_manifest_of(shipped: DiscoveredPlugin, manifest: Manifest) -> bool:
    if not shipped.valid or shipped.manifest is None:
        return False
    return _artifact_hash(parse_manifest(shipped.manifest)) == _artifact_hash(manifest)


def _fill_version(version: CapaVersion, manifest: Manifest) -> None:
    version.manifest = manifest.model_dump(mode="json")
    version.artifact_hash = _artifact_hash(manifest)
    version.permissions = list(manifest.permissions)
    version.capabilities = list(manifest.capabilities)
    version.entry_points = dict(manifest.entry_points)


async def install_with_dependencies(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    found: DiscoveredPlugin,
    origin: str,
    principal: Principal | None = None,
    confirmed: Collection[str] = (),
    _seen: set[str] | None = None,
) -> CapaVersion | None:
    """Install `found` for `tenant_id`, first recursively installing any
    not-yet-installed `plugin_depends` entries (design §9). Never enables a
    dependency -- only `install_plugin` runs for it, exactly as if an
    operator had installed it manually and not yet clicked Enable.

    Moved here from `api/v1/capas.py` (was `_install_with_dependencies`) so
    both the REST route and the Copilot gateway's `capa.install` operation
    can call it without a service module importing a route module. Domain
    exceptions (`PluginError`/`MissingDependencyError`) replace the two
    `HTTPException` raises the route-local version used -- callers map them
    to their own transport's error shape (`HTTPException` for the REST
    route, `InvalidOperation` for the Copilot gateway).
    """
    plugin_id = found.plugin_id
    seen = _seen if _seen is not None else set()
    if plugin_id in seen:
        return None
    seen.add(plugin_id)

    if not found.valid or found.manifest is None:
        raise PluginError(found.error or "invalid manifest")

    for dep_name in found.manifest.get("plugin_depends") or []:
        already_installed = (
            await db.execute(select(Capa).where(Capa.tenant_id == tenant_id, Capa.name == dep_name))
        ).scalar_one_or_none()
        if already_installed is None:
            dep = find_plugin(dep_name)
            if dep is None:
                msg = f"{plugin_id} depends on a plugin not found on disk: {dep_name}"
                raise MissingDependencyError(msg)
            await install_with_dependencies(
                db,
                tenant_id=tenant_id,
                found=dep,
                origin=origin,
                principal=principal,
                confirmed=confirmed,
                _seen=seen,
            )

    try:
        return await install_plugin(
            db,
            tenant_id=tenant_id,
            manifest_data=found.manifest,
            origin=origin,
            principal=principal,
            confirmed=confirmed,
        )
    except ManifestError as exc:
        # As one that could not be read from the disk.
        raise PluginError(str(exc)) from exc


async def _assign_named_skills(
    db: AsyncSession, *, tenant_id: uuid.UUID, agent_id: uuid.UUID, skill_names: list[str]
) -> None:
    """Turn an agent template's `skills` name list into real `SkillAssignment`
    rows -- the read side of the runtime's own skill resolution
    (`skills/runtime.py`), which only ever looks at `SkillAssignment`, never at
    `Agent.definition["skills"]`. A name with no matching LOCAL Skill row in
    this tenant yet (its sibling `skill` capa may not be installed) is skipped,
    not raised -- same "malformed/incomplete data does not block the rest of
    the install" convention `materialise.py` already uses.

    `Skill.name` has no unique constraint on `(tenant_id, name)` -- an
    archived skill sharing a name with a live one is a real (if unlikely)
    shape, and `scalar_one_or_none()` raises `MultipleResultsFound` on it,
    which is not a `PluginError` and would 500 the whole install. Note this
    intentionally does NOT filter by `origin`: a department/agent template's
    sibling `skill` capa materialises its Skill row with `origin="store"`
    (materialise.py), not "local" -- the export side's "only local skills
    are exportable" rule is a property of the SOURCE tenant's data, not a
    constraint on what this install-side lookup may bind to in the TARGET
    tenant. Filtering to live rows only and taking the first deterministically
    (oldest wins) avoids the crash without narrowing which row it can find."""
    for name in skill_names:
        skill = (
            (
                await db.execute(
                    select(Skill)
                    .where(
                        Skill.tenant_id == tenant_id,
                        Skill.name == name,
                        Skill.deleted_at.is_(None),
                    )
                    .order_by(Skill.created_at)
                )
            )
            .scalars()
            .first()
        )
        if skill is None or skill.current_version_id is None:
            continue
        db.add(
            SkillAssignment(
                tenant_id=tenant_id,
                agent_id=agent_id,
                skill_version_id=skill.current_version_id,
            )
        )
    await db.flush()


async def _create_trigger_if_present(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    agent_id: uuid.UUID,
    trigger: dict[str, object] | None,
    config: dict[str, str],
) -> None:
    """Goes through `triggers/service.py::create_trigger` -- the single funnel
    every trigger creation is required to go through (see that function's own
    docstring) -- rather than constructing a `Trigger` row directly. A
    hand-built row never got `next_run_at` set, and the scheduler only ever
    selects `next_run_at <= now` (triggers/scheduler.py); a NULL there can
    never satisfy that comparison, so every trigger installed from a capa
    template was silently, permanently dead. Routing through `create_trigger`
    also gets cron-expression validation (a hand-edited manifest's
    `cron_expression` is an unvalidated `str` at the `TemplateAgent` schema
    level) and startup jitter for free.

    `config` substitutes {{field_key}} tokens into `task_text`/
    `cron_expression` before validation -- see `_substitute_template_values`."""
    if not trigger:
        return
    try:
        await create_trigger_row(
            db,
            tenant_id=tenant_id,
            agent_id=agent_id,
            kind="cron",
            task_text=_substitute_template_values(str(trigger.get("task_text", "")), config),
            cron_expression=_substitute_template_values(
                str(trigger.get("cron_expression", "")), config
            ),
        )
    except InvalidTriggerConfig as exc:
        raise PluginError(f"invalid trigger in template: {exc}") from exc


def _without_logins(grants: dict[str, Any]) -> dict[str, Any]:
    """A template's narrowing or frame without the logins its tools name."""
    tools = grants.get("tools")
    return {**grants, "tools": without_logins(tools)} if isinstance(tools, Mapping) else grants


async def _checked_template_narrowing(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    frame: dict[str, Any],
    narrowing: dict[str, Any],
    agent_name: str,
) -> dict[str, Any]:
    """A template agent's narrowing, through the one check every writer of
    an agent's narrowing goes through (`check_agent_narrowing`): refused
    when it goes beyond the department or sets a threshold that would never
    hold. A login it names is left out: it cannot be one of this tenant's."""
    from oc8.connections.value_spec import check_agent_narrowing

    narrowing = _without_logins(narrowing)
    try:
        checked = await check_agent_narrowing(
            db, tenant_id=tenant_id, frame=frame, narrowing=narrowing, stored=None
        )
    except ValueError as exc:
        raise PluginError(f"invalid narrowing for {agent_name!r}: {exc}") from exc
    if checked.violations:
        raise PluginError(
            f"the narrowing of {agent_name!r} goes beyond its department: "
            + "; ".join(str(v.__dict__) for v in checked.violations)
        )
    if checked.unenforceable:
        raise PluginError(
            f"the narrowing of {agent_name!r} sets an amount limit that would never hold on "
            + ", ".join(checked.unenforceable)
        )
    return checked.narrowing


async def _bind_hire_logins(
    db: AsyncSession,
    *,
    agent: Agent,
    hired_by: uuid.UUID | None,
    bindings: Sequence[HireBinding],
    actor_id: uuid.UUID | None = None,
    principal: Principal | None = None,
) -> None:
    """Fix each bound integration's tools to the chosen login through the one
    writer of tool access. In a personal department (`hired_by`, the owner):
    the member's own (their consent, plan Ruling 9) or an organisation login
    the personal department has enabled. In a standard department (`hired_by`
    None): an organisation login enabled for it, which the binding rests on.
    `actor_id` and `principal` are who hired, for the binding and its audit
    event; the owner themselves when not named."""
    from oc8.connections.access_write import write_tool_access

    actor_id = actor_id if actor_id is not None else hired_by
    for binding in bindings:
        await write_tool_access(
            db,
            agent=agent,
            tool_key=binding.integration.tool_key,
            mode="fixed",
            oauth_connection_id=binding.oauth_connection_id,
            credential_id=binding.credential_id,
            set_by_member_id=actor_id,
            set_with_manage=False,
            actor_type="operator",
            actor_id=actor_id,
            principal=principal,
            audit=(
                # An organisation login the department has enabled: the
                # runtime accepts it there (`department_targets`).
                {"consent": "organisation", "at_hire": True}
                if binding.organisation
                else {
                    "consent": "owner",
                    "confirm_share": True,
                    "target_owner_member_id": str(hired_by),
                    "at_hire": True,
                }
            ),
        )


@dataclass(frozen=True)
class TriggerOff:
    """A template trigger a hire created switched off: its settings are not
    enough to listen with yet (`triggers.service.SETTINGS_INCOMPLETE`)."""

    #: Its position among the template's triggers (`template_triggers`).
    trigger: int
    source: str
    event_type: str
    #: What is missing, in the words of the declaration or the capa's check.
    reason: str


@dataclass
class HireReport:
    """What a hire did that the person hiring should be told."""

    triggers_off: list[TriggerOff] = dataclass_field(default_factory=list)
    #: A copy of an agent (`agents.hire_copy`): the knowledge grants and skill
    #: assignments of the source left out because the person hiring may not
    #: read or use them.
    dropped_knowledge: int = 0
    dropped_skills: int = 0
    #: ... and the source's own rules left out because they no longer fit
    #: the copy (`guardrails.save.copy_rules`).
    dropped_rules: int = 0


def template_triggers(spec: Mapping[str, Any]) -> list[dict[str, Any]]:
    """An agent template's triggers in the one order every reader uses -- the
    preview, the hire and the settings a hire names by position: `triggers`,
    then the single `trigger`."""
    triggers = [dict(t) for t in spec.get("triggers") or [] if isinstance(t, Mapping)]
    if spec.get("trigger"):
        triggers.append(dict(spec["trigger"]))
    return triggers


def _checked_trigger_settings(
    triggers: Sequence[Mapping[str, Any]],
    settings: Mapping[int, Mapping[str, Any]],
    bound: set[str],
) -> None:
    """Settings may be named only for a trigger the hire creates and that
    takes any: an event trigger whose capa a login was chosen for."""
    for index in sorted(settings):
        trig = triggers[index] if 0 <= index < len(triggers) else None
        if trig is None or trig.get("kind", "cron") != "event":
            raise HireSettingsRefused(f"trigger {index} of the template takes no settings")
        if str(trig.get("source", "")) not in bound:
            raise HireSettingsRefused(
                f"trigger {index} of the template is not created: "
                f"no login was chosen for {trig.get('source')!r}"
            )


async def _create_template_triggers(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    agent_id: uuid.UUID,
    triggers: Sequence[Mapping[str, Any]],
    config: dict[str, str],
    hired_by: uuid.UUID | None,
    bound: set[str],
    settings: Mapping[int, Mapping[str, Any]],
    report: HireReport,
) -> list[Trigger]:
    """An agent template's `triggers`: every cron trigger, and an event
    trigger only when its `source` is a capa the hire bound (Ruling 6). An
    event trigger listens on the login the agent is now fixed to for that
    capa's tools (`polled_event_target`). In a personal department they are
    created by the member acting for themselves (`hired_by`, plan Ruling 11).
    Each goes through `create_trigger`, as `_create_trigger_if_present` does;
    `{{key}}` tokens of the template's setup fill the task text and the cron
    expression.

    `settings` (by position in `triggers`) replace the template's own
    `config` for that trigger: what the person hiring filled in. Either way
    they are checked like any trigger's. Ones that are well-formed but not
    enough yet -- a trigger that would watch nothing -- do not fail the hire:
    the trigger is created switched off and named in `report`.

    A copy of an agent (`agents.hire_copy`) passes its source's triggers in
    the same shape, and two things a template's never carry (its manifest
    forbids them): a `webhook` trigger (`carries_messages` with it), created
    with a fresh URL token `create_trigger` mints, and a trigger's `name`, `precondition` and
    cron `timezone`."""
    from oc8.triggers.service import polled_event_target

    created: list[Trigger] = []
    for index, trig in enumerate(triggers):
        try:
            task_text = _substitute_template_values(str(trig.get("task_text", "")), config)
            name = str(trig["name"]) if trig.get("name") else None
            if trig.get("kind", "cron") == "cron":
                created.append(
                    await create_trigger_row(
                        db,
                        tenant_id=tenant_id,
                        agent_id=agent_id,
                        kind="cron",
                        task_text=task_text,
                        cron_expression=_substitute_template_values(
                            str(trig.get("cron_expression", "")), config
                        ),
                        timezone=str(trig["timezone"]) if trig.get("timezone") else None,
                        name=name,
                        created_by_member_id=hired_by,
                        acts_for_creator=hired_by is not None,
                    )
                )
                continue
            if trig.get("kind") == "webhook":
                # Anyone who reaches its URL fires it: never through the
                # creator's own account by default.
                created.append(
                    await create_trigger_row(
                        db,
                        tenant_id=tenant_id,
                        agent_id=agent_id,
                        kind="webhook",
                        task_text=task_text,
                        name=name,
                        created_by_member_id=hired_by,
                        carries_messages=trig.get("carries_messages") is True,
                    )
                )
                continue
            source = str(trig.get("source", ""))
            if source not in bound:
                continue
            event_type = str(trig.get("event_type", ""))
            target = await polled_event_target(
                db,
                agent_id=agent_id,
                event_source=source,
                event_type=event_type,
                creator=hired_by,
            )
            if target is None and index in settings:
                # An event nobody polls for has no settings to take.
                raise HireSettingsRefused(f"trigger {index} of the template takes no settings")
            given = settings[index] if index in settings else trig.get("config")
            trigger = await create_trigger_row(
                db,
                tenant_id=tenant_id,
                agent_id=agent_id,
                kind="event",
                task_text=task_text,
                event_source=source,
                event_type=event_type,
                event_target=target,
                event_config=dict(given or {}) if target is not None else None,
                created_by_member_id=hired_by,
                acts_for_creator=hired_by is not None,
                incomplete_off=True,
                name=name,
                precondition=str(trig["precondition"]) if trig.get("precondition") else None,
            )
            created.append(trigger)
            if trigger.last_skip_reason == SETTINGS_INCOMPLETE:
                reason = await settings_refusal(db, trigger)
                report.triggers_off.append(TriggerOff(index, source, event_type, reason or ""))
        except TriggerSettingsRefused as exc:
            if index in settings:
                raise HireSettingsRefused(f"trigger {index} of the template: {exc}") from exc
            raise PluginError(f"invalid trigger in template: {exc}") from exc
        except InvalidTriggerConfig as exc:
            # Not about the settings (no poller, no login, too many triggers):
            # the template's failure, whatever the hire named.
            raise PluginError(f"invalid trigger in template: {exc}") from exc
    return created


async def _stamp_owner_hire(
    db: AsyncSession, *, agent: Agent, hired_by: uuid.UUID, triggers: Sequence[Trigger]
) -> None:
    """Stamp the member's bindings and triggers against v1, once everything
    they confirm exists: a binding written after another changes what the
    first one confirmed. The hire token is the member's consent to all of
    it (Ruling T8-I1), so every row is stamped -- held back like every stamp
    but the owner's confirmation card (Ruling FR-C1), on the skill set the
    hire recorded (`record_created_skills`)."""
    from oc8.connections.confirmation import stamp_binding, stamp_trigger

    rows = (
        await db.execute(select(AgentToolAccess).where(AgentToolAccess.agent_id == agent.id))
    ).scalars()
    for row in rows:
        await stamp_binding(db, row, agent, confirmed_by=hired_by)
    for trigger in triggers:
        await stamp_trigger(db, trigger, confirmed_by=hired_by)
    await db.flush()


async def _narrowing_for_chosen(
    db: AsyncSession, spec: Mapping[str, Any], bindings: Sequence[HireBinding]
) -> dict[str, Any]:
    """The template's narrowing without the tools of a connection it names
    that the hire did not choose: a template that works with either of two
    capas grants the agent only the one it was given a login for."""
    narrowing = dict(spec.get("narrowing") or {})
    tools = narrowing.get("tools")
    declared = {
        str(name)
        for key in ("connections_any", "connections_optional")
        for name in spec.get(key) or []
    }
    if not isinstance(tools, Mapping) or not declared:
        return narrowing
    from oc8.connections.integrations import installed_integrations

    chosen = {binding.integration.name for binding in bindings}
    # A capa's tools are keyed by its connection's name, which need not be the
    # capa's own; one that is not installed can only be told by its name.
    tool_keys = {
        item.integration.name: item.integration.tool_key
        for item in await installed_integrations(db)
    }
    dropped = {tool_keys.get(name, name) for name in declared - chosen}
    narrowing["tools"] = {key: value for key, value in tools.items() if key not in dropped}
    return narrowing


async def hire_department(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    department_id: uuid.UUID,
    owner_hire: bool,
    owner_member_id: uuid.UUID | None = None,
) -> Department:
    """The live department a hire goes into. A personal department only for
    the member's own hire (`owner_hire`) -- and, when `owner_member_id` is
    named, only that member's -- since a personal department's agents answer
    to its owner alone (the same rule as `api.deps.authorize_agent_write`).
    Anything else is "department not found"."""
    dept = await live_department(db, tenant_id=tenant_id, department_id=department_id)
    if dept is None:
        raise PluginError("department not found")
    if dept.kind == DEPARTMENT_KIND_PERSONAL and (
        not owner_hire or (owner_member_id is not None and dept.owner_member_id != owner_member_id)
    ):
        raise PluginError("department not found")
    return dept


async def hire_narrowing(
    db: AsyncSession,
    *,
    dept: Department,
    narrowing: dict[str, Any],
    fit_to_frame: bool,
    agent_name: str,
    what: str,
) -> dict[str, Any]:
    """A hired agent's narrowing, checked for `dept`: tightened to its frame
    first when `fit_to_frame`, within a personal department's frame, the
    personal department's capacity held, and through the check every writer
    of a narrowing goes through (`_checked_template_narrowing`). `what` names
    what the hire is from in the refusal ("template", "agent")."""
    if fit_to_frame:
        narrowing = fit_narrowing_to_frame(dict(dept.frame or {}), narrowing)
    try:
        enforce_personal_narrowing(dept, narrowing)
    except PersonalFrameViolation as exc:
        raise PluginError(
            f"the {what} grants tools the personal department does not allow"
        ) from exc
    # Raises `PersonalDepartmentRefused` (the cap, or the owner left), which
    # the routes map to a 409.
    await ensure_personal_capacity(db, dept)
    return await _checked_template_narrowing(
        db,
        tenant_id=dept.tenant_id,
        frame=dict(dept.frame or {}),
        narrowing=narrowing,
        agent_name=agent_name,
    )


async def add_hired_agent(
    db: AsyncSession,
    agent: Agent,
    dept: Department,
    *,
    gated: bool,
    copy_from: GuardrailSet | None = None,
    hired_by: uuid.UUID | None = None,
) -> int:
    """Add a just-built hired agent: its rules before its v1 (its department's
    and its narrowing's, `start_template_rules`; for a copy of an agent also
    the source's published rules `copy_from`, `copy_rules`, tested for the
    member `hired_by`), its hire request
    when the hire gate holds it, and its own fresh, empty memory store.
    Returns how many of `copy_from`'s rules were left out (0 for a template
    hire)."""
    db.add(agent)
    await db.flush()
    dropped = 0
    if copy_from is None:
        await start_template_rules(db, agent, dept)
    else:
        dropped = await copy_rules(db, agent, dept, source_rules=copy_from, member_id=hired_by)
    if gated:
        await create_hire_request(db, agent=agent)
    db.add(MemoryStore(tenant_id=agent.tenant_id, tier="agent", owner_id=agent.id))
    await db.flush()
    return dropped


async def finish_hire(
    db: AsyncSession,
    *,
    agent: Agent,
    member: uuid.UUID | None,
    triggers: Sequence[Mapping[str, Any]],
    config: dict[str, str],
    bindings: Sequence[HireBinding],
    settings: Mapping[int, Mapping[str, Any]],
    report: HireReport,
    actor_id: uuid.UUID | None,
    principal: Principal | None,
) -> None:
    """What every hire does after its v1 is published, in plan Ruling 11's
    order. A member's own hire into their personal department (`member`):
    the skills it was hired with recorded, the member's bindings, the
    triggers created as the member, then every stamp against v1. Any other
    hire: organisation logins bound by `actor_id`, and the triggers created
    on them for nobody. An event trigger is created only for a capa a
    binding names (`_create_template_triggers`)."""
    bound = {binding.integration.name for binding in bindings}
    if member is not None:
        from oc8.connections.confirmation import record_created_skills

        # Ruling FR-I2: the skills the member hired, before any stamp, so a
        # skill added later waits even when nothing is stamped.
        await record_created_skills(db, agent)
        await _bind_hire_logins(
            db, agent=agent, hired_by=member, bindings=bindings, principal=principal
        )
        created = await _create_template_triggers(
            db,
            tenant_id=agent.tenant_id,
            agent_id=agent.id,
            triggers=triggers,
            config=config,
            hired_by=member,
            bound=bound,
            settings=settings,
            report=report,
        )
        await _stamp_owner_hire(db, agent=agent, hired_by=member, triggers=created)
        return
    await _bind_hire_logins(
        db,
        agent=agent,
        hired_by=None,
        bindings=bindings,
        actor_id=actor_id,
        principal=principal,
    )
    await _create_template_triggers(
        db,
        tenant_id=agent.tenant_id,
        agent_id=agent.id,
        triggers=triggers,
        config=config,
        hired_by=None,
        bound=bound,
        settings=settings,
        report=report,
    )


def template_scope(manifest: dict[str, Any]) -> str:
    """Where an agent_template may be hired: "department" (default) or "personal"."""
    return str((manifest.get("agent_template") or {}).get("scope") or "department")


@dataclass(frozen=True)
class TemplateTriggerPreview:
    kind: str
    task_text: str
    cron_expression: str | None = None
    source: str | None = None
    event_type: str | None = None
    #: An event trigger's settings as the template writes them: what the hire
    #: wizard's form starts with.
    config: dict[str, str] | None = None


@dataclass(frozen=True)
class TemplateAgentPreview:
    """What hiring an agent template fills the hire wizard with: the texts the
    agent would get (setup values substituted, as at hire) and its triggers."""

    name: str
    role_title: str
    mission: str
    triggers: list[TemplateTriggerPreview]


async def template_agent_preview(db: AsyncSession, version: CapaVersion) -> TemplateAgentPreview:
    mf = version.manifest or {}
    spec = dict(mf.get("agent_template") or {})
    config = await _load_installation_config(db, capa_id=version.capa_id)
    triggers = [
        TemplateTriggerPreview(
            kind=str(t.get("kind", "cron")),
            task_text=_substitute_template_values(str(t.get("task_text", "")), config),
            cron_expression=str(t["cron_expression"]) if t.get("cron_expression") else None,
            source=str(t["source"]) if t.get("source") else None,
            event_type=str(t["event_type"]) if t.get("event_type") else None,
            config=(
                {str(k): str(v) for k, v in (t.get("config") or {}).items()}
                if t.get("kind") == "event"
                else None
            ),
        )
        for t in template_triggers(spec)
    ]
    return TemplateAgentPreview(
        name=str(spec.get("name") or mf.get("name", "Agent")),
        role_title=_substitute_template_values(str(spec.get("role_title") or ""), config),
        mission=_substitute_template_values(str(spec.get("mission") or ""), config),
        triggers=triggers,
    )


@dataclass(frozen=True)
class HireOverrides:
    """What the hire wizard changed on top of an agent template (see
    `instantiate_agent`). None keeps the template's value."""

    role_title: str | None = None
    mission: str | None = None
    model_config_id: uuid.UUID | None = None
    avatar_color: str | None = None


async def instantiate_agent(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    version: CapaVersion,
    department_id: uuid.UUID,
    name: str | None = None,
    owner_hire: bool = False,
    hired_by: uuid.UUID | None = None,
    bindings: Sequence[HireBinding] = (),
    overrides: HireOverrides | None = None,
    trigger_settings: Mapping[int, Mapping[str, Any]] | None = None,
    report: HireReport | None = None,
    actor_id: uuid.UUID | None = None,
    principal: Principal | None = None,
) -> Agent:
    """Hire one agent from an agent_template version into a live
    department. add/flush only -- the endpoint owns the commit.

    `overrides` are what the hiring person changed in the hire wizard after
    the template filled it in: name, role, mission, model and avatar colour.
    None of them grants anything -- tools, skills and triggers stay the
    template's (and, for a personal hire, what the member confirmed).

    `owner_hire=True` is passed by one caller only, the member's own hire
    (`POST /personal-department/agents`): it alone may target a personal
    department. Any other caller -- the admin capa route -- gets "department
    not found" for one, since a personal department's agents answer to its
    owner alone (the same rule as `api.deps.authorize_agent_write`).

    A hire into a personal department is exempt from the tenant's
    `require_hire_approval` (plan ruling 4, `agents.hire.hire_is_gated`): the
    administrator enabling the template's capa is the approval. Such a hire
    raises no hire request and never starts `pending_approval`; otherwise the
    owner, approver in their own department, would approve their own hire.

    `hired_by` (the owner, with `owner_hire`) and `bindings` (checked by
    `departments.personal_hire.resolve_hire_bindings`): a personal hire runs
    plan Ruling 11's order -- the agent, v1, the member's bindings, the
    template's triggers created as the member, then every stamp against v1.
    A hire into a standard department binds organisation logins the
    department may use (`resolve_department_bindings`) and creates the
    template's `triggers` on them, after v1 as well.

    `trigger_settings`: the settings the person hiring filled in for a
    template trigger, by its position in `template_triggers`; they replace
    the template's own for it (`_create_template_triggers`). A template's
    narrowing for a connection it names (`connections_any`,
    `connections_optional`) applies only when that connection was chosen.
    `report` collects what the hire did that the person should be told.
    `actor_id` (the member hiring) and `principal` are recorded on the login
    bindings and their audit events; they grant nothing.
    """
    mf = version.manifest
    if mf.get("type", "agent_template") != "agent_template":
        raise PluginError("only agent_template plugins can be instantiated as agents")
    dept = await hire_department(
        db, tenant_id=tenant_id, department_id=department_id, owner_hire=owner_hire
    )
    is_personal_dept = dept.kind == DEPARTMENT_KIND_PERSONAL
    is_personal_template = template_scope(mf) == "personal"
    if is_personal_template and not is_personal_dept:
        raise PluginError("a personal template can only be hired into a personal department")
    if not is_personal_template and is_personal_dept:
        raise PluginError("a personal department can only hire a personal template")
    # Same shape as one entry under department_template.agents — when present,
    # mission/persona land on the Agent row. Absent = legacy thin instantiate.
    spec = dict(mf.get("agent_template") or {})
    triggers = template_triggers(spec)
    bound = {binding.integration.name for binding in bindings}
    settings = dict(trigger_settings or {})
    _checked_trigger_settings(triggers, settings, bound)
    report = report if report is not None else HireReport()
    narrowing = await hire_narrowing(
        db,
        dept=dept,
        narrowing=await _narrowing_for_chosen(db, spec, bindings),
        # The organisation's personal frame is the ceiling: the template's
        # rules are tightened to fit it rather than refusing the hire.
        fit_to_frame=is_personal_dept,
        agent_name=str(spec.get("name") or mf.get("name", "Agent")),
        what="template",
    )
    config = await _load_installation_config(db, capa_id=version.capa_id)
    definition: dict[str, object] = {
        "plugin": mf.get("name", ""),
        "version": version.semver,
        "persona": _substitute_template_values(str(spec.get("persona", "")), config),
        "skills": list(spec.get("skills") or []),
    }
    if spec.get("max_steps"):
        definition["max_steps"] = int(spec["max_steps"])
    # The tenant's hire gate holds a template's agents like any hire -- except
    # in a personal department (see the docstring).
    gated = await hire_is_gated(db, tenant_id=tenant_id, department=dept)
    ov = overrides or HireOverrides()
    presentation: dict[str, object] = {"prompt_starters": list(spec.get("prompt_starters") or [])}
    if ov.avatar_color:
        presentation["avatar_color"] = ov.avatar_color
    agent = Agent(
        tenant_id=tenant_id,
        department_id=department_id,
        name=name or str(spec.get("name") or mf.get("name", "Agent")),
        role_title=(
            ov.role_title
            if ov.role_title is not None
            else _substitute_template_values(str(spec.get("role_title") or ""), config)
        ),
        mission=(
            ov.mission
            if ov.mission is not None
            else _substitute_template_values(str(spec.get("mission") or ""), config)
        ),
        model_config_id=ov.model_config_id,
        status=initial_status(gated=gated),
        narrowing=narrowing,
        definition=definition,
        # `presentation` is the DISPLAY side of an agent (agent_to_dto reads it);
        # `definition` is the behavioural side. A prompt starter is a UI
        # affordance, so it belongs here.
        presentation=presentation,
    )
    await add_hired_agent(db, agent, dept, gated=gated)
    await _assign_named_skills(
        db, tenant_id=tenant_id, agent_id=agent.id, skill_names=list(spec.get("skills") or [])
    )
    member_hire = owner_hire and is_personal_dept and hired_by is not None
    if not member_hire:
        await _create_trigger_if_present(
            db,
            tenant_id=tenant_id,
            agent_id=agent.id,
            trigger=spec.get("trigger"),
            config=config,
        )
    # v1 in the same transaction as the hire, after the skill assignments, so
    # the snapshot includes them -- same create-and-publish shape as
    # api/v1/agents_write.py::create_agent. Every run is pinned to a version;
    # an agent without one would run off its live row.
    await publish_version(db, agent, at_hire=True, origin="system")
    await finish_hire(
        db,
        agent=agent,
        member=hired_by if member_hire else None,
        # The single `trigger` was created above, as it always was, outside a
        # member's hire.
        triggers=triggers if member_hire else [dict(t) for t in spec.get("triggers") or []],
        config=config,
        bindings=bindings,
        settings=settings,
        report=report,
        actor_id=actor_id,
        principal=principal,
    )
    return agent


async def instantiate_department(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    version: CapaVersion,
    name: str | None = None,
) -> Department:
    """Create a Department + its team of stopped Agents from a department_template
    plugin version. add/flush only -- the endpoint owns the commit."""
    mf = version.manifest
    if mf.get("type") != "department_template" or not mf.get("department_template"):
        raise PluginError("only department_template plugins can be instantiated as departments")
    config = await _load_installation_config(db, capa_id=version.capa_id)
    spec = mf["department_template"]
    agent_defs = _expand_agent_defs(list(spec.get("agents", [])), config)

    names = [a["name"] for a in agent_defs]
    if len(names) != len(set(names)):
        raise PluginError("template agent names must be unique")
    nameset = set(names)
    for a in agent_defs:
        rt = a.get("reports_to")
        if rt is not None and rt not in nameset:
            raise PluginError(f"reports_to references an unknown agent: {rt!r}")

    template_frame = _without_logins(dict(spec.get("frame", {})))
    dept = Department(
        tenant_id=tenant_id,
        name=name or mf.get("name", "Department"),
        # Typed: a template's `write`/`send` means "may change" (`modify`).
        frame=typed_frame(template_frame, grant_legacy=True),
        # Captured once, here, and never refreshed by a later template
        # upgrade -- see the column's own docstring (models/core.py) for why.
        frame_capa_defaults=typed_frame(template_frame, grant_legacy=True),
    )
    db.add(dept)
    await db.flush()

    lead_id: uuid.UUID | None = None
    # The tenant's hire gate holds a template's agents like any hire.
    gated = await require_hire_approval(db, tenant_id=tenant_id)
    for a in agent_defs:
        narrowing = await _checked_template_narrowing(
            db,
            tenant_id=tenant_id,
            frame=dict(dept.frame or {}),
            narrowing=dict(a.get("narrowing", {})),
            agent_name=str(a["name"]),
        )
        agent = Agent(
            tenant_id=tenant_id,
            department_id=dept.id,
            name=a["name"],
            role_title=_substitute_template_values(str(a.get("role_title", "")), config),
            mission=_substitute_template_values(str(a.get("mission", "")), config),
            is_team_lead=bool(a.get("is_team_lead", False)),
            status=initial_status(gated=gated),
            narrowing=narrowing,
            definition={
                "plugin": mf.get("name", ""),
                "version": version.semver,
                "persona": _substitute_template_values(str(a.get("persona", "")), config),
                "reports_to": a.get("reports_to"),
                "skills": list(a.get("skills", [])),
                **({"max_steps": int(a["max_steps"])} if a.get("max_steps") else {}),
            },
            presentation={"prompt_starters": list(a.get("prompt_starters") or [])},
        )
        db.add(agent)
        await db.flush()
        await start_template_rules(db, agent, dept)
        if gated:
            await create_hire_request(db, agent=agent)
        db.add(MemoryStore(tenant_id=tenant_id, tier="agent", owner_id=agent.id))
        await _assign_named_skills(
            db, tenant_id=tenant_id, agent_id=agent.id, skill_names=list(a.get("skills") or [])
        )
        await _create_trigger_if_present(
            db,
            tenant_id=tenant_id,
            agent_id=agent.id,
            trigger=a.get("trigger"),
            config=config,
        )
        runtime_name = str(a.get("runtime") or "").strip()
        if runtime_name:
            agent.runtime_ref = await _runtime_ref_for_template(
                db, tenant_id=tenant_id, plugin_name=runtime_name
            )
        # Per agent, after its skills and runtime -- see instantiate_agent.
        await publish_version(db, agent, at_hire=True, origin="system")
        if lead_id is None and agent.is_team_lead:
            lead_id = agent.id

    if lead_id is not None:
        dept.team_lead_agent_id = lead_id
    await db.flush()
    return dept
