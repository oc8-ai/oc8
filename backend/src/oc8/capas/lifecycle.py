"""Plugin lifecycle: consent-gated enable, disable, and the failure
circuit-breaker that quarantines a misbehaving plugin (§13.5).

Enabling registers a plugin's declared ``handles`` bindings. Trusted
(first_party/verified) plugins get an ``InProcessExecutor`` bound to the
callable their entry point offered; community plugins keep the sandboxed
executor and never run code in this process.

Enabling also materialises the data a data-only plugin ships (see
``oc8.capas.materialise``) -- idempotently, and never undone by disabling.
"""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from collections.abc import Collection
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8.capas.claude_hooks import register_claude_hooks_for_capa, unregister_claude_hooks_for_capa
from oc8.capas.discovery import find_plugin, on_disk_deferred_permissions
from oc8.capas.manifest import DEFERRABLE_PERMISSIONS
from oc8.capas.materialise import materialise_plugin_data
from oc8.capas.service import PluginError
from oc8.data_rights.systems import claim_capa_names
from oc8.hooks.executor import InProcessExecutor, SandboxedExecutor
from oc8.hooks.registry import HookRegistry, get_hook_registry
from oc8.hooks.types import HookHandler
from oc8.models import Capa, CapaInstallation, CapaVersion

if TYPE_CHECKING:
    from oc8.auth import Principal

CIRCUIT_BREAKER_THRESHOLD = 5

logger = logging.getLogger(__name__)


async def _unregister_and_teardown(reg: HookRegistry, capa_id: uuid.UUID | str) -> None:
    """Unregister a plugin's handlers and best-effort tear down any
    sandboxed containers they held. A teardown failure never blocks the
    disable/quarantine from completing (orphaned-container cleanup is
    best-effort, not load-bearing for the state transition)."""
    capa_key = str(capa_id)
    removed = reg.unregister_plugin(capa_key)
    for handler in removed:
        if isinstance(handler.executor, SandboxedExecutor):
            try:
                await handler.executor.teardown()
            except Exception:
                logger.exception(
                    "sandbox teardown failed for plugin %s (point %s)",
                    capa_id,
                    handler.point,
                )


def _register_claude_hooks(
    tenant_id: uuid.UUID,
    plugin: Capa,
    version: CapaVersion,
    granted: list[str],
) -> None:
    manifest = version.manifest or {}
    claude_hooks = manifest.get("claude_hooks")
    if not claude_hooks:
        return
    discovered = find_plugin(plugin.name)
    if discovered is None:
        logger.warning("plugin %s has claude_hooks but is not on disk", plugin.name)
        return
    register_claude_hooks_for_capa(
        tenant_id,
        capa_id=str(plugin.id),
        plugin_name=plugin.name,
        capa_path=discovered.path,
        trust_level=plugin.trust_level,
        granted_permissions=granted,
        claude_hooks=claude_hooks,
    )


def _unregister_claude_hooks(tenant_id: uuid.UUID, capa_id: uuid.UUID | str) -> None:
    unregister_claude_hooks_for_capa(tenant_id, capa_id=str(capa_id))


class ConsentError(PluginError):
    pass


class QuarantinedError(PluginError):
    """Raised when ``enable_plugin`` is called on an installation the
    circuit breaker has quarantined. Quarantine is a deliberate stop; it
    must never be silently reversible by calling enable again with valid
    consent -- that would let a caller bypass the breaker outright. There is
    no un-quarantine endpoint (out of scope here); an operator must clear
    the installation's state through some other explicit path before
    enable_plugin will accept it again."""


async def _installation(
    db: AsyncSession, tenant_id: uuid.UUID, capa_id: uuid.UUID
) -> CapaInstallation:
    inst = (
        await db.execute(select(CapaInstallation).where(CapaInstallation.capa_id == capa_id))
    ).scalar_one_or_none()
    if inst is None:
        inst = CapaInstallation(tenant_id=tenant_id, capa_id=capa_id, status="installed")
        db.add(inst)
        await db.flush()
    return inst


def deferred_permissions(version: CapaVersion) -> set[str]:
    """The permissions this version lets a tenant grant after enabling.

    Re-checked against ``DEFERRABLE_PERMISSIONS`` here, not only when the
    manifest is parsed: the stored row is what enable reads, and a stale or
    edited one must not turn an ordinary permission into one nobody consents to.
    """
    declared = set((version.manifest or {}).get("deferred_permissions") or [])
    return declared & DEFERRABLE_PERMISSIONS


def effective_deferred_permissions(version: CapaVersion, name: str) -> set[str]:
    """Deferred if EITHER the installed version or the manifest on disk defers
    it. Fails closed: a stale install never skips the consent the disk code
    asks for."""
    return deferred_permissions(version) | on_disk_deferred_permissions(name)


def consent_required(version: CapaVersion) -> list[str]:
    """What enabling this version must be granted: its permissions minus the
    deferred ones. What an enable on the operator's behalf passes."""
    return sorted(set(version.permissions) - deferred_permissions(version))


async def _current_version(db: AsyncSession, plugin: Capa) -> CapaVersion | None:
    if plugin.current_version_id is None:
        return None
    return await db.get(CapaVersion, plugin.current_version_id)


def _trusted_handlers(plugin: Capa) -> dict[str, object]:
    """In-process handlers a trusted plugin offers through its entry point.

    A failure to load is not fatal here: the plugin still enables, it simply
    contributes no handlers (the loader logs and quarantines it).
    """
    from oc8.capas.contributions import hooks_for
    from oc8.capas.discovery import find_plugin
    from oc8.capas.loader import load_plugin

    discovered = find_plugin(plugin.name)
    if discovered is None or not load_plugin(discovered):
        return {}
    return dict(hooks_for(plugin.name))


def _register_hooks(
    tenant_id: uuid.UUID, plugin: Capa, version: CapaVersion, granted: list[str]
) -> None:
    """Register the plugin's declared ``handles`` bindings into the hook registry.

    Trusted (first_party/verified) plugins get an ``InProcessExecutor`` bound to
    the callable their entry point offered. This used to be refused outright
    because resolving that callable "requires entry-point loading, a later
    sub-project" -- that loader now exists, so the restriction is gone.

    Community plugins keep the sandboxed path with ``fn=None``. Their code is
    never run in this process. (That path is still gated on the §8.5 sandbox
    worker, which remains a stub -- so a community handler registers but cannot
    yet execute.)

    A point must be BOTH declared in the manifest and offered by the entry
    point. Declaring without offering leaves nothing to run; offering without
    declaring would let a plugin hook a point its consent screen never showed.
    """
    reg = get_hook_registry(tenant_id)
    is_community = plugin.trust_level == "community"
    offered = {} if is_community else _trusted_handlers(plugin)
    executor: object = (
        SandboxedExecutor(tenant_id=tenant_id, grants={str(plugin.id): granted})
        if is_community
        else InProcessExecutor()
    )
    for binding in version.manifest.get("handles", []):
        point = binding["point"] if isinstance(binding, dict) else binding.point
        priority = (
            int(binding.get("priority", 50)) if isinstance(binding, dict) else binding.priority
        )
        replace = (
            bool(binding.get("replace", False)) if isinstance(binding, dict) else binding.replace
        )
        fn = offered.get(point)
        if not is_community and fn is None:
            # Declared but never offered: registering it would give the bus a
            # handler whose executor asserts fn is not None, i.e. a guaranteed
            # failure on every dispatch.
            logger.warning(
                "plugin %s declares hook %r but its entry point offers no handler",
                plugin.name,
                point,
            )
            continue
        reg.register_handler(
            HookHandler(
                plugin_id=str(plugin.id),
                point=point,
                priority=priority,
                replace=replace,
                fn=fn,  # type: ignore[arg-type]
                executor=executor,  # type: ignore[arg-type]
            )
        )


async def enable_plugin(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    capa_id: uuid.UUID,
    granted_permissions: list[str],
    grant_deferred: str | None = None,
    principal: Principal | None = None,
    confirmed: Collection[str] = (),
) -> CapaInstallation:
    """Enable the capa's current version with the caller's consent.

    A deferred permission is never granted here, whatever the caller asks
    for: only ``grant_deferred_permission`` grants one, through the internal
    ``grant_deferred`` parameter. One granted earlier is kept for as long as
    the version still defers it, even when the caller leaves it out.

    ``principal``: who enables it, for the audit of what that withdraws.
    ``confirmed``: as for ``install_plugin``.
    """
    plugin = await db.get(Capa, capa_id)
    if plugin is None:
        raise PluginError("plugin not found")
    version = await _current_version(db, plugin)
    if version is None:
        raise PluginError("plugin has no current version")
    # A deferred permission is granted later (grant_deferred_permission), so
    # enabling never waits on it.
    deferred = effective_deferred_permissions(version, plugin.name)
    required = set(version.permissions) - deferred
    if not required.issubset(set(granted_permissions)):
        raise ConsentError(f"missing consent for: {sorted(required - set(granted_permissions))}")
    inst = await _installation(db, tenant_id, capa_id)
    if inst.status == "quarantined":
        raise QuarantinedError(
            f"plugin {capa_id} installation is quarantined by the circuit "
            "breaker and cannot be silently re-enabled"
        )
    # Again after installing: a release may have been given since.
    await claim_capa_names(
        db,
        tenant_id=tenant_id,
        capa=plugin.name,
        manifest=version.manifest,
        principal=principal,
        confirmed=confirmed,
    )
    if inst.status == "enabled":
        # Re-enable of an already-enabled installation (e.g. re-consent
        # after a permission change): tear down the prior registration
        # first so enable_plugin is idempotent -- otherwise this would
        # append a second HookHandler for the same plugin_id/point, firing
        # twice per dispatch. Capabilities need no such care: they are read
        # from the installation row per check, so re-enabling cannot
        # double-count and disabling cannot under-count.
        await _unregister_and_teardown(get_hook_registry(tenant_id), capa_id)
        _unregister_claude_hooks(tenant_id, capa_id)
    kept = set(inst.granted_permissions or []) & deferred
    if grant_deferred is not None and grant_deferred in deferred:
        kept.add(grant_deferred)
    requested = [p for p in dict.fromkeys(granted_permissions) if p not in deferred]
    granted_permissions = [*requested, *sorted(kept)]
    inst.status = "enabled"
    inst.version_id = version.id
    inst.granted_permissions = list(granted_permissions)
    inst.enabled_at = dt.datetime.now(tz=dt.UTC)
    inst.disabled_reason = None
    inst.failure_count = 0
    await db.flush()
    try:
        _register_hooks(tenant_id, plugin, version, list(granted_permissions))
        _register_claude_hooks(tenant_id, plugin, version, list(granted_permissions))
        # Data-only plugin types (skill / flow_template / tool_pack) become real
        # rows here: they carry no code, so enable is the only moment they can
        # take effect. Idempotent, and never undone by disable_plugin.
        await materialise_plugin_data(db, tenant_id=tenant_id, version=version, principal=principal)
    except BaseException:
        # The caller's transaction rolls back on this error; the in-process
        # registries must not keep handlers for a plugin the database never
        # enabled (fail closed).
        await forget_plugin_runtime(tenant_id, capa_id)
        raise
    return inst


class NotDeferredError(PluginError):
    """The permission is not one the capa's current version defers."""


class NotEnabledError(PluginError):
    """A deferred permission is granted on an enabled installation only."""


async def grant_deferred_permission(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    capa_id: uuid.UUID,
    permission: str,
    principal: Principal | None = None,
) -> CapaInstallation:
    """Grant one permission the capa deferred at enable. Idempotent.

    Goes through ``enable_plugin`` with the widened grant, so hooks are
    re-registered with it and the grant is recorded exactly as an enable is.
    """
    plugin = await db.get(Capa, capa_id)
    if plugin is None:
        raise PluginError("plugin not found")
    version = await _current_version(db, plugin)
    if version is None:
        raise PluginError("plugin has no current version")
    if permission not in effective_deferred_permissions(version, plugin.name):
        raise NotDeferredError(f"{permission!r} is not a deferred permission of this capa")
    inst = (
        await db.execute(select(CapaInstallation).where(CapaInstallation.capa_id == capa_id))
    ).scalar_one_or_none()
    if inst is None or inst.status != "enabled":
        raise NotEnabledError("a deferred permission is granted on an enabled capa only")
    if permission in inst.granted_permissions:
        return inst
    # A full re-enable, on purpose: hooks re-register with the widened grant,
    # and like any re-enable it resets `failure_count` and `enabled_at` and
    # re-runs the (idempotent) materialise step.
    return await enable_plugin(
        db,
        tenant_id=tenant_id,
        capa_id=capa_id,
        granted_permissions=list(inst.granted_permissions),
        grant_deferred=permission,
        principal=principal,
    )


async def forget_plugin_runtime(tenant_id: uuid.UUID, capa_id: uuid.UUID) -> None:
    """Drop a plugin's in-process hook and Claude-hook registrations without
    touching the database -- for undoing an enable whose transaction is about
    to roll back."""
    await _unregister_and_teardown(get_hook_registry(tenant_id), capa_id)
    _unregister_claude_hooks(tenant_id, capa_id)


async def disable_plugin(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    capa_id: uuid.UUID,
    reason: str | None = None,
) -> CapaInstallation:
    plugin = await db.get(Capa, capa_id)
    if plugin is None:
        raise PluginError("plugin not found")
    inst = await _installation(db, tenant_id, capa_id)
    was_enabled = inst.status == "enabled"
    inst.status = "disabled"
    inst.disabled_reason = reason
    await db.flush()
    if was_enabled:
        await _unregister_and_teardown(get_hook_registry(tenant_id), capa_id)
        _unregister_claude_hooks(tenant_id, capa_id)
    return inst


async def record_failure(
    db: AsyncSession, *, tenant_id: uuid.UUID, capa_id: uuid.UUID
) -> CapaInstallation:
    plugin = await db.get(Capa, capa_id)
    if plugin is None:
        raise PluginError("plugin not found")
    inst = await _installation(db, tenant_id, capa_id)
    inst.failure_count += 1
    if inst.failure_count >= CIRCUIT_BREAKER_THRESHOLD and inst.status != "quarantined":
        inst.status = "quarantined"
        inst.disabled_reason = "circuit breaker: too many hook failures"
        await _unregister_and_teardown(get_hook_registry(tenant_id), capa_id)
        _unregister_claude_hooks(tenant_id, capa_id)
    await db.flush()
    return inst
