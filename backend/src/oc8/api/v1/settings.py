"""Tenant settings for the signed-in organization and approval policies."""

from __future__ import annotations

import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field, field_validator

from oc8 import models as m
from oc8.agents.hire import require_hire_approval, set_require_hire_approval
from oc8.api.deps import CurrentPrincipal, DbSession, require_permission
from oc8.audit import append_event
from oc8.auth.passkey import passkey_available
from oc8.auth.totp_gate import member_id_for_principal
from oc8.auth.two_factor_policy import (
    MAX_GRACE_DAYS,
    METHODS,
    SETTINGS_KEY,
    TwoFactorPolicy,
    enrolled_methods,
    is_org_admin,
    policy_for,
    requires_member,
)
from oc8.authz.permissions import MANAGE, SETTINGS, VIEW, perm
from oc8.connections.blocked import (
    BLOCKED_SYSTEMS_SETTING,
    blockable_systems,
    blocked_systems,
    set_blocked_systems,
    unknown_systems,
)
from oc8.copilot.followups import max_active_followups
from oc8.copilot.member_skills import (
    personal_choice,
    personal_skill_owners,
    release_skill,
    set_personal_choice,
)
from oc8.copilot.skills import (
    CopilotSkill,
    list_copilot_skills,
    set_copilot_skill,
    set_copilot_skills,
)
from oc8.credentials.service import list_credentials
from oc8.learning.calls import LEARNING_TENANT_SETTING
from oc8.mail.send import active_smtp_credential
from oc8.schemas.base import CamelModel
from oc8.schemas.dto import CopilotPersonalSkillOwnerDTO
from oc8.secrets.keyprovider import SecretStoreUnavailable
from oc8.tenants.settings import change_settings, locked_organization
from oc8.triggers.zones import valid_timezone

router = APIRouter()


class HireApprovalSetting(BaseModel):
    enabled: bool


class LearningSetting(BaseModel):
    """The tenant-wide "learn from outcomes" switch: off stops every agent
    (and Oscar) learning, whatever its own switch says."""

    enabled: bool


class CopilotSettings(CamelModel):
    max_active_followups: int = Field(ge=1, le=100)
    #: Which organisation skills a person may switch on for their own
    #: Copilot: the ones released one by one ("released"), or every one
    #: ("all"). Omitted on a write, it stays as it is.
    personal_skill_choice: Literal["released", "all"] | None = None
    #: The systems, by tool key, that nobody may use through a login of their own, and Oscar
    #: not at all (`connections.blocked`). Omitted on a write, they stay as they are.
    blocked_systems: list[Annotated[str, Field(min_length=1, max_length=200)]] | None = Field(
        default=None, max_length=200
    )


class BlockableSystemDTO(CamelModel):
    tool_key: str
    label: str
    blocked: bool


class SystemBlock(CamelModel):
    tool_key: str = Field(min_length=1, max_length=200)
    blocked: bool


class CopilotSkillDTO(CamelModel):
    skill_id: str
    name: str
    description: str
    category: str | None = None
    semver: str
    #: The systems the skill's procedure calls. The Copilot reaches each only
    #: for a person who may use it.
    systems: list[str]
    enabled: bool
    #: Set while the Copilot still runs an older version than `semver`.
    pinned_semver: str | None = None
    #: Released for people to switch on for themselves.
    released: bool = False


class CopilotSkillRelease(CamelModel):
    released: bool


class CopilotSkillSwitch(CamelModel):
    enabled: bool


class CopilotSkillsSwitch(CamelModel):
    enabled: bool
    #: The skills to switch; omitted, every skill of the organisation.
    skill_ids: list[uuid.UUID] | None = None


class TwoFactorSettingsUpdate(CamelModel):
    requirement: Literal["off", "optional", "admins", "everyone"]
    methods: list[Literal["totp", "email", "passkey"]]
    grace_days: int = Field(ge=0, le=MAX_GRACE_DAYS)


class TwoFactorSettings(TwoFactorSettingsUpdate):
    #: Whether outgoing mail is configured; `email` cannot be allowed without it.
    email_available: bool
    #: Whether the public URL can carry a passkey (HTTPS, or localhost);
    #: `passkey` cannot be allowed without it.
    passkey_available: bool


class OrganizationSettings(BaseModel):
    id: str
    name: str
    slug: str
    tier: str
    region: str
    #: Which of this tenant's `smtp_server` credentials outbound mail
    #: actually goes through (`oc8.mail.send.active_smtp_credential`).
    #: `None` means no mail server is configured, and every `send_mail`
    #: for this tenant quietly returns False.
    active_smtp_credential_id: str | None = None
    #: IANA zone a new agent schedule is read in unless it names another.
    timezone: str = "UTC"


class OrganizationSettingsUpdate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    region: str = Field(min_length=1, max_length=80)
    #: Three-state on purpose, read via `model_fields_set` below: OMITTED
    #: leaves the current pointer alone, an explicit `null` clears it, an id
    #: selects that credential. Treating omitted as null instead would mean
    #: the existing settings form -- which posts only {name, region}
    #: (frontend/src/lib/hooks.ts `useUpdateOrganizationSettings`) -- silently
    #: disconnected the mail server every time an admin renamed the org, and
    #: password reset would stop working with nothing on screen to say why.
    active_smtp_credential_id: str | None = None
    #: Omitted leaves the zone as it is (forms that post only name/region).
    timezone: str | None = Field(default=None, max_length=64)

    @field_validator("timezone")
    @classmethod
    def known_zone(cls, value: str | None) -> str | None:
        return valid_timezone(value) if value is not None else None

    @field_validator("name", "region")
    @classmethod
    def non_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        return value


def _organization_to_dto(organization: m.Organization) -> OrganizationSettings:
    return OrganizationSettings(
        id=str(organization.id),
        name=organization.name,
        slug=organization.slug,
        tier=organization.tier,
        region=organization.region,
        active_smtp_credential_id=organization.settings.get("active_smtp_credential_id"),
        timezone=organization.timezone,
    )


@router.get(
    "/settings/organization",
    response_model=OrganizationSettings,
    dependencies=[Depends(require_permission(perm(SETTINGS, VIEW)))],
)
async def get_organization_settings(
    db: DbSession, principal: CurrentPrincipal
) -> OrganizationSettings:
    organization = await db.get(m.Organization, principal.tenant_id)
    if organization is None:
        raise HTTPException(status_code=404, detail="organization not found")
    return _organization_to_dto(organization)


@router.put(
    "/settings/organization",
    response_model=OrganizationSettings,
    dependencies=[Depends(require_permission(perm(SETTINGS, MANAGE)))],
)
async def put_organization_settings(
    body: OrganizationSettingsUpdate,
    db: DbSession,
    principal: CurrentPrincipal,
) -> OrganizationSettings:
    organization = await db.get(m.Organization, principal.tenant_id)
    if organization is None:
        raise HTTPException(status_code=404, detail="organization not found")
    organization.name = body.name
    organization.region = body.region
    resource: dict[str, object] = {"organization_id": str(organization.id), "by": principal.subject}
    if body.timezone is not None and body.timezone != organization.timezone:
        # New schedules move to it; recorded so a changed default is traceable.
        resource["timezone"] = {"from": organization.timezone, "to": body.timezone}
        organization.timezone = body.timezone
    if "active_smtp_credential_id" in body.model_fields_set:
        if body.active_smtp_credential_id is not None:
            # Server-side filter (credentials/service.py:108-115), so this
            # never walks every credential the tenant owns.
            smtp_credentials = await list_credentials(
                db,
                tenant_id=principal.tenant_id,
                credential_type="smtp_server",
                owner="organisation",
            )
            if not any(str(c.id) == body.active_smtp_credential_id for c in smtp_credentials):
                raise HTTPException(status_code=404, detail="smtp_server credential not found")
        await change_settings(
            db,
            principal.tenant_id,
            {"active_smtp_credential_id": body.active_smtp_credential_id},
        )
    await append_event(
        db,
        tenant_id=principal.tenant_id,
        actor_type="operator",
        actor_id=None,
        category="admin",
        action="organization.settings.updated",
        resource=resource,
        principal=principal,
    )
    await db.commit()
    return _organization_to_dto(organization)


@router.get(
    "/settings/hire-approval",
    response_model=HireApprovalSetting,
    dependencies=[Depends(require_permission(perm(SETTINGS, VIEW)))],
)
async def get_hire_approval(db: DbSession, principal: CurrentPrincipal) -> HireApprovalSetting:
    enabled = await require_hire_approval(db, tenant_id=principal.tenant_id)
    return HireApprovalSetting(enabled=enabled)


@router.put(
    "/settings/hire-approval",
    response_model=HireApprovalSetting,
    dependencies=[Depends(require_permission(perm(SETTINGS, MANAGE)))],
)
async def put_hire_approval(
    body: HireApprovalSetting,
    db: DbSession,
    principal: CurrentPrincipal,
) -> HireApprovalSetting:
    await set_require_hire_approval(db, tenant_id=principal.tenant_id, enabled=body.enabled)
    await db.commit()
    return HireApprovalSetting(enabled=body.enabled)


@router.get(
    "/settings/learning",
    response_model=LearningSetting,
    dependencies=[Depends(require_permission(perm(SETTINGS, VIEW)))],
)
async def get_learning_setting(db: DbSession, principal: CurrentPrincipal) -> LearningSetting:
    organization = await db.get(m.Organization, principal.tenant_id)
    settings = (organization.settings or {}) if organization is not None else {}
    # Only an explicit False is off (`learning.calls.learning_switched_on`).
    return LearningSetting(enabled=settings.get(LEARNING_TENANT_SETTING, True) is not False)


@router.put(
    "/settings/learning",
    response_model=LearningSetting,
    dependencies=[Depends(require_permission(perm(SETTINGS, MANAGE)))],
)
async def put_learning_setting(
    body: LearningSetting, db: DbSession, principal: CurrentPrincipal
) -> LearningSetting:
    organization = await locked_organization(db, principal.tenant_id)
    if organization is None:
        raise HTTPException(status_code=404, detail="organization not found")
    before = (organization.settings or {}).get(LEARNING_TENANT_SETTING, True) is not False
    await change_settings(db, principal.tenant_id, {LEARNING_TENANT_SETTING: body.enabled})
    await append_event(
        db,
        tenant_id=principal.tenant_id,
        actor_type="operator",
        actor_id=None,
        category="admin",
        action="organization.settings.updated",
        resource={
            "organization_id": str(organization.id),
            "by": principal.subject,
            "before": {LEARNING_TENANT_SETTING: before},
            "after": {LEARNING_TENANT_SETTING: body.enabled},
        },
        principal=principal,
    )
    await db.commit()
    return body


@router.get(
    "/settings/copilot",
    response_model=CopilotSettings,
    dependencies=[Depends(require_permission(perm(SETTINGS, VIEW)))],
)
async def get_copilot_settings(db: DbSession, principal: CurrentPrincipal) -> CopilotSettings:
    return CopilotSettings(
        max_active_followups=await max_active_followups(db, tenant_id=principal.tenant_id),
        personal_skill_choice=await personal_choice(db, tenant_id=principal.tenant_id),
        blocked_systems=sorted(await blocked_systems(db, principal.tenant_id)),
    )


@router.put(
    "/settings/copilot",
    response_model=CopilotSettings,
    dependencies=[Depends(require_permission(perm(SETTINGS, MANAGE)))],
)
async def put_copilot_settings(
    body: CopilotSettings, db: DbSession, principal: CurrentPrincipal
) -> CopilotSettings:
    # Before the block list is read: it is compared, and goes on record.
    organization = await locked_organization(db, principal.tenant_id)
    if organization is None:
        raise HTTPException(status_code=404, detail="organization not found")
    if unknown := await unknown_systems(db, principal.tenant_id, body.blocked_systems or []):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, f"no such system: {', '.join(unknown)}"
        )
    await change_settings(
        db, principal.tenant_id, {"copilot_max_active_followups": body.max_active_followups}
    )
    if body.personal_skill_choice is not None:
        await set_personal_choice(
            db, tenant_id=principal.tenant_id, choice=body.personal_skill_choice
        )
    changed: dict[str, Any] = {}
    if body.blocked_systems is not None:
        before = sorted(await blocked_systems(db, principal.tenant_id))
        await set_blocked_systems(db, tenant_id=principal.tenant_id, tool_keys=body.blocked_systems)
        after = sorted(await blocked_systems(db, principal.tenant_id))
        if after != before:
            changed = {
                "before": {BLOCKED_SYSTEMS_SETTING: before},
                "after": {BLOCKED_SYSTEMS_SETTING: after},
            }
    await append_event(
        db,
        tenant_id=principal.tenant_id,
        actor_type="operator",
        actor_id=None,
        category="admin",
        action="organization.settings.updated",
        resource={"organization_id": str(organization.id), "by": principal.subject, **changed},
        principal=principal,
    )
    await db.commit()
    return CopilotSettings(
        max_active_followups=body.max_active_followups,
        personal_skill_choice=await personal_choice(db, tenant_id=principal.tenant_id),
        blocked_systems=sorted(await blocked_systems(db, principal.tenant_id)),
    )


async def _systems(db: DbSession, tenant_id: uuid.UUID) -> list[BlockableSystemDTO]:
    return [
        BlockableSystemDTO(tool_key=one.tool_key, label=one.label, blocked=one.blocked)
        for one in await blockable_systems(db, tenant_id)
    ]


@router.get(
    "/settings/copilot/systems",
    response_model=list[BlockableSystemDTO],
    dependencies=[Depends(require_permission(perm(SETTINGS, MANAGE)))],
)
async def list_blockable_systems(
    db: DbSession, principal: CurrentPrincipal
) -> list[BlockableSystemDTO]:
    """The systems an administrator may block for people's own logins."""
    return await _systems(db, principal.tenant_id)


@router.put(
    "/settings/copilot/systems",
    response_model=list[BlockableSystemDTO],
    dependencies=[Depends(require_permission(perm(SETTINGS, MANAGE)))],
)
async def block_system(
    body: SystemBlock, db: DbSession, principal: CurrentPrincipal
) -> list[BlockableSystemDTO]:
    """Block one system or open it. The page changes one at a time: a whole list sent back
    from what it read before would open what somebody else has blocked since."""
    organization = await locked_organization(db, principal.tenant_id)
    if organization is None:
        raise HTTPException(status_code=404, detail="organization not found")
    key = body.tool_key.strip()
    if await unknown_systems(db, principal.tenant_id, [key]):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"no such system: {key}")
    before = await blocked_systems(db, principal.tenant_id)
    after = before | {key} if body.blocked else before - {key}
    if after != before:
        await set_blocked_systems(db, tenant_id=principal.tenant_id, tool_keys=after)
        await append_event(
            db,
            tenant_id=principal.tenant_id,
            actor_type="operator",
            actor_id=None,
            category="admin",
            action="organization.settings.updated",
            resource={
                "organization_id": str(organization.id),
                "by": principal.subject,
                "before": {BLOCKED_SYSTEMS_SETTING: sorted(before)},
                "after": {BLOCKED_SYSTEMS_SETTING: sorted(after)},
            },
            principal=principal,
        )
    systems = await _systems(db, principal.tenant_id)
    await db.commit()
    return systems


def _copilot_skill_dto(skill: CopilotSkill) -> CopilotSkillDTO:
    return CopilotSkillDTO(
        skill_id=str(skill.skill_id),
        name=skill.name,
        description=skill.description,
        category=skill.category,
        semver=skill.semver,
        systems=list(skill.systems),
        enabled=skill.enabled,
        pinned_semver=skill.pinned_semver,
        released=skill.released,
    )


@router.get(
    "/settings/copilot/skills",
    response_model=list[CopilotSkillDTO],
    dependencies=[Depends(require_permission(perm(SETTINGS, VIEW)))],
)
async def get_copilot_skills(db: DbSession, principal: CurrentPrincipal) -> list[CopilotSkillDTO]:
    """The organisation's skills, each with whether Oscar offers it."""
    skills = await list_copilot_skills(db, tenant_id=principal.tenant_id)
    # The Copilot's agent row is created on first use; keep it.
    await db.commit()
    return [_copilot_skill_dto(s) for s in skills]


@router.put(
    "/settings/copilot/skills",
    response_model=list[CopilotSkillDTO],
    dependencies=[Depends(require_permission(perm(SETTINGS, MANAGE)))],
)
async def put_copilot_skills(
    body: CopilotSkillsSwitch, db: DbSession, principal: CurrentPrincipal
) -> list[CopilotSkillDTO]:
    """Switch several skills at once for Oscar: the ones named, or all.
    A skill already on keeps the version Oscar has."""
    skills, changed = await set_copilot_skills(
        db, tenant_id=principal.tenant_id, enabled=body.enabled, skill_ids=body.skill_ids
    )
    if changed:
        await append_event(
            db,
            tenant_id=principal.tenant_id,
            actor_type="operator",
            actor_id=None,
            category="admin",
            action="copilot.skills.enabled" if body.enabled else "copilot.skills.disabled",
            resource={"skills": changed, "by": principal.subject},
            principal=principal,
        )
    await db.commit()
    return [_copilot_skill_dto(s) for s in skills]


@router.put(
    "/settings/copilot/skills/{skill_id}",
    response_model=CopilotSkillDTO,
    dependencies=[Depends(require_permission(perm(SETTINGS, MANAGE)))],
)
async def put_copilot_skill(
    skill_id: uuid.UUID, body: CopilotSkillSwitch, db: DbSession, principal: CurrentPrincipal
) -> CopilotSkillDTO:
    """Switch one skill on or off for Oscar, for everybody it works for."""
    skill = await set_copilot_skill(
        db, tenant_id=principal.tenant_id, skill_id=skill_id, enabled=body.enabled
    )
    if skill is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "skill not found")
    await append_event(
        db,
        tenant_id=principal.tenant_id,
        actor_type="operator",
        actor_id=None,
        category="admin",
        action="copilot.skill.enabled" if body.enabled else "copilot.skill.disabled",
        resource={"skill_id": str(skill_id), "skill": skill.name, "by": principal.subject},
        principal=principal,
    )
    await db.commit()
    return _copilot_skill_dto(skill)


@router.put(
    "/settings/copilot/skills/{skill_id}/release",
    response_model=CopilotSkillDTO,
    dependencies=[Depends(require_permission(perm(SETTINGS, MANAGE)))],
)
async def put_copilot_skill_release(
    skill_id: uuid.UUID, body: CopilotSkillRelease, db: DbSession, principal: CurrentPrincipal
) -> CopilotSkillDTO:
    """Release a skill for people to switch on for their own Oscar, or take
    that back: who chose it stops getting it from their next turn."""
    if not await release_skill(
        db, tenant_id=principal.tenant_id, skill_id=skill_id, released=body.released
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "skill not found")
    skill = next(
        (
            s
            for s in await list_copilot_skills(db, tenant_id=principal.tenant_id)
            if s.skill_id == skill_id
        ),
        None,
    )
    if skill is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "skill not found")
    await append_event(
        db,
        tenant_id=principal.tenant_id,
        actor_type="operator",
        actor_id=None,
        category="admin",
        action="copilot.skill.released" if body.released else "copilot.skill.release_revoked",
        resource={"skill_id": str(skill_id), "skill": skill.name, "by": principal.subject},
        principal=principal,
    )
    await db.commit()
    return _copilot_skill_dto(skill)


@router.get(
    "/settings/copilot/personal-skills",
    response_model=list[CopilotPersonalSkillOwnerDTO],
    dependencies=[Depends(require_permission(perm(SETTINGS, VIEW)))],
)
async def get_personal_skill_owners(
    db: DbSession, principal: CurrentPrincipal
) -> list[CopilotPersonalSkillOwnerDTO]:
    """The skills people wrote for their own Oscar: whose, and the name.
    Their text is the person's own and is not served here."""
    return [
        CopilotPersonalSkillOwnerDTO(
            member_id=str(member_id), member_name=member_name, name=name, enabled=enabled
        )
        for member_id, member_name, name, enabled in await personal_skill_owners(
            db, tenant_id=principal.tenant_id
        )
    ]


async def _two_factor_dto(
    db: DbSession, organization: m.Organization, policy: TwoFactorPolicy
) -> TwoFactorSettings:
    mail = await active_smtp_credential(db, tenant_id=organization.id) is not None
    return TwoFactorSettings(
        requirement=policy.requirement,
        methods=list(policy.methods),
        grace_days=policy.grace_days,
        email_available=mail,
        passkey_available=passkey_available(),
    )


@router.get(
    "/settings/organization/two-factor",
    response_model=TwoFactorSettings,
    dependencies=[Depends(require_permission(perm(SETTINGS, VIEW)))],
)
async def get_two_factor_settings(db: DbSession, principal: CurrentPrincipal) -> TwoFactorSettings:
    organization = await db.get(m.Organization, principal.tenant_id)
    if organization is None:
        raise HTTPException(status_code=404, detail="organization not found")
    return await _two_factor_dto(db, organization, policy_for(organization))


@router.put(
    "/settings/organization/two-factor",
    response_model=TwoFactorSettings,
    dependencies=[Depends(require_permission(perm(SETTINGS, MANAGE)))],
)
async def put_two_factor_settings(
    body: TwoFactorSettingsUpdate, db: DbSession, principal: CurrentPrincipal
) -> TwoFactorSettings:
    """Save the organisation's two-factor policy.

    Refused when it would leave nothing to sign in with: no method while 2FA
    is on, email without a mail server to send the code, passkeys without a
    public URL a browser will create one for, or a policy that
    requires the saving admin to use a method they do not hold. The last one
    is what keeps a save from locking every admin out: whoever tightens the
    policy has already proven they can satisfy it.
    """
    organization = await db.get(m.Organization, principal.tenant_id)
    if organization is None:
        raise HTTPException(status_code=404, detail="organization not found")
    wanted = set(body.methods)
    new = TwoFactorPolicy(
        requirement=body.requirement,
        methods=tuple(x for x in METHODS if x in wanted),
        grace_days=body.grace_days,
    )
    if new.requirement != "off" and not new.methods:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "Allow at least one method, or turn two-factor authentication off.",
        )
    if (
        "email" in new.methods
        and await active_smtp_credential(db, tenant_id=principal.tenant_id) is None
    ):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "A code by email needs outgoing mail. Configure a mail server first.",
        )
    if "passkey" in new.methods and not passkey_available():
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "Passkeys need the public URL to use HTTPS (or localhost). Set it up first.",
        )
    member_id = await member_id_for_principal(db, principal)
    member = await db.get(m.OrgMember, member_id) if member_id is not None else None
    admin = member is not None and await is_org_admin(db, member)
    if requires_member(new, admin=admin):
        held = await enrolled_methods(db, member.id) if member is not None else []
        if not any(x in new.methods for x in held):
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "This policy would require you to use a second factor you have not set up. "
                "Set up one of the allowed methods first.",
            )

    await locked_organization(db, principal.tenant_id)
    old = policy_for(organization)
    await change_settings(db, principal.tenant_id, {SETTINGS_KEY: new.as_settings()})
    await append_event(
        db,
        tenant_id=principal.tenant_id,
        actor_type="operator",
        actor_id=None,
        category="admin",
        action="organization.settings.updated",
        resource={
            "organization_id": str(organization.id),
            "by": principal.subject,
            "two_factor": {"from": old.as_settings(), "to": new.as_settings()},
        },
        principal=principal,
    )
    dto = await _two_factor_dto(db, organization, new)
    await db.commit()
    return dto


class WebSearchSettings(CamelModel):
    """The tenant's web search provider (spec §10). Never the API key, and
    never the platform default's address or key: `source` says only whether
    search comes from the tenant's own setting or the platform."""

    provider: Literal["searxng", "brave", "tavily", "off"] | None = None
    #: The tenant's own SearXNG address; None for any other source.
    base_url: str | None = None
    #: Whether the tenant stored an API key of its own.
    has_key: bool = False
    source: Literal["tenant", "platform"] | None = None
    #: Whether the operator configured a platform default at all -- what the
    #: "default" choice falls back to. Nothing more about it.
    platform_available: bool = False


class WebSearchSettingsUpdate(CamelModel):
    #: None removes the tenant's setting (the platform default applies again);
    #: "off" switches web search off for this tenant.
    provider: Literal["searxng", "brave", "tavily", "off"] | None = None
    base_url: str | None = Field(default=None, max_length=500)
    #: Write-only. Omitted or blank keeps the stored key.
    api_key: str | None = Field(default=None, max_length=500)


async def _web_search_dto(db: DbSession, tenant_id: uuid.UUID) -> WebSearchSettings:
    from oc8.websearch.providers import PROVIDERS
    from oc8.websearch.service import effective_source, platform_config, tenant_setting

    setting = await tenant_setting(db, tenant_id=tenant_id)
    source = await effective_source(db, tenant_id=tenant_id)
    platform = platform_config()
    if setting.provider is not None:
        provider = setting.provider if setting.provider in (*PROVIDERS, "off") else "off"
        return WebSearchSettings(
            provider=provider,  # type: ignore[arg-type]
            base_url=setting.base_url if provider == "searxng" else None,
            has_key=setting.has_key,
            source="tenant" if source == "tenant" else None,
            platform_available=platform is not None,
        )
    return WebSearchSettings(
        provider=platform.provider if platform is not None else None,
        has_key=setting.has_key,
        source=source,
        platform_available=platform is not None,
    )


@router.get(
    "/settings/web-search",
    response_model=WebSearchSettings,
    dependencies=[Depends(require_permission(perm(SETTINGS, VIEW)))],
)
async def get_web_search_settings(db: DbSession, principal: CurrentPrincipal) -> WebSearchSettings:
    return await _web_search_dto(db, principal.tenant_id)


@router.put(
    "/settings/web-search",
    response_model=WebSearchSettings,
    dependencies=[Depends(require_permission(perm(SETTINGS, MANAGE)))],
)
async def put_web_search_settings(
    body: WebSearchSettingsUpdate, db: DbSession, principal: CurrentPrincipal
) -> WebSearchSettings:
    """Choose the tenant's provider. SearXNG needs an http(s) base URL
    without a login in it; Brave and Tavily need a key, new or stored. The
    address is checked against the outbound guard on every search, not here."""
    from oc8.websearch.providers import KEYED_PROVIDERS
    from oc8.websearch.service import base_url_problem, save_tenant_setting, tenant_setting

    base_url = (body.base_url or "").strip() or None
    api_key = (body.api_key or "").strip() or None
    if body.provider == "searxng":
        problem = base_url_problem(base_url or "")
        if problem is not None:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, problem)
    if api_key is not None and not api_key.isprintable():
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "The API key contains characters it cannot have."
        )
    if body.provider in KEYED_PROVIDERS and api_key is None:
        current = await tenant_setting(db, tenant_id=principal.tenant_id)
        # A stored key is kept only for the provider it was given for.
        if not (current.has_key and current.provider == body.provider):
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT, "This provider needs an API key."
            )
    try:
        await save_tenant_setting(
            db,
            tenant_id=principal.tenant_id,
            provider=body.provider,
            base_url=base_url,
            api_key=api_key,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="organization not found") from exc
    except SecretStoreUnavailable as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    await append_event(
        db,
        tenant_id=principal.tenant_id,
        actor_type="operator",
        actor_id=None,
        category="admin",
        action="organization.settings.updated",
        resource={
            "organization_id": str(principal.tenant_id),
            "by": principal.subject,
            # Never the key; only whether a new one was given.
            "web_search": {"provider": body.provider, "new_key": api_key is not None},
        },
        principal=principal,
    )
    dto = await _web_search_dto(db, principal.tenant_id)
    await db.commit()
    return dto
