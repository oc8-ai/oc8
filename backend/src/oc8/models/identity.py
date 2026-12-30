"""The people a tenant knows, and where each of them stands (§1).

Until now a human was five claims in a JWT and nothing else. There was no row
for a person anywhere in the schema, so the sentence "his department, and not
the whole company's" had no term it could be true in: `GET /approvals` filtered
on status alone and handed back every pending approval in the tenant.

Two tables, and the split matters. `org_member` is WHO -- one row per human the
tenant has seen, minted from the token's `sub`. `org_member_department` is a
SEAT: this person, this department, this seat role. A person's authority is the
union of their seats, read live from these rows on every request.

**Nothing here is in the token.** No new claim, no change to `auth/principal.py`.
A seat granted or revoked takes effect on the caller's next request rather than
on their next token refresh -- non-negotiable for authority that releases money,
and the reason `POST /members/.../departments/...` does not need to talk to
an external identity provider at all.

**Revoked, not deleted.** "Who could approve this, and until when" is the first
question an audit asks; a DELETE answers it with silence. Same reason
`ApprovalChannelBinding.revoked_at` exists.

**No `org_role` mirror column.** A denormalised copy of the token's role would be
two sources of truth for one fact, written on every request and consulted by one
caller -- stale in exactly the direction that costs money.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from oc8.db.base import Base, TimestampMixin
from oc8.models._mixins import PkMixin, SoftDeleteMixin, TenantMixin


class OrgMember(Base, PkMixin, TenantMixin, TimestampMixin, SoftDeleteMixin):
    """A human this tenant knows about. The IdP owns the login; this owns WHERE
    they stand."""

    __tablename__ = "org_member"

    #: The token's `sub`, verbatim and un-normalised. Whatever the IdP sends is
    #: what identifies the person, because anything else is a guess we would have
    #: to keep guessing the same way for ever.
    subject: Mapped[str] = mapped_column(Text, nullable=False)
    #: The same person as a uuid, derived exactly as `api/v1/channels.py`'s
    #: `_subject_id` already derives it (`uuid5(NAMESPACE_URL, f"oc8:subject:{sub}")`,
    #: or the subject itself when it already parses as a uuid). It earns its own
    #: column because the messenger door has no token at all: an inbound Telegram
    #: message arrives carrying only `ApprovalChannelBinding.user_id`, and that
    #: value is this one. Without it, the person behind a binding is unresolvable
    #: and the channel path cannot be scoped.
    subject_uuid: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    display_name: Mapped[str] = mapped_column(
        Text, nullable=False, default="", server_default=text("''")
    )
    #: The address this person signs in with, for display only. Copied from the
    #: token's `email` claim whenever it is present and differs; for local
    #: password sign-in it is the subject itself. NEVER an identity: nothing
    #: looks a person up by it, because an IdP lets people change it and two
    #: subjects can report the same address.
    email: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    #: "Sees and decides in every department, including ones created after this
    #: row was written." A boolean rather than a set holding every department id:
    #: a set has to be remembered every time a department is created, and the one
    #: time it is forgotten a CEO silently stops seeing a department's approvals.
    #:
    #: Given and taken back by an administrator (`POST /members`), audited. Before 0.92.0
    #: linking a messenger set it too, for whoever could decide everywhere just then;
    #: `GET /members` marks those who still have it from there.
    all_departments: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    #: The tenant-defined role this person has been given, if an administrator
    #: has given them one. `role.id`, with a composite FK on `(tenant_id,
    #: role_id)` and `ON DELETE RESTRICT` -- deleting a role somebody holds must
    #: be a 409 that names the holders, never a silent demotion of forty people.
    #:
    #: **NULL is not "no permissions". NULL is "the token decides", which is what
    #: happens today.** This column is an OVERRIDE, not a union term: no member
    #: row and a NULL here resolve identically, to `permissions_for(token.role)`,
    #: byte for byte. A union could not demote anybody -- every human on every
    #: live tenant is minted `org_admin` -- so assigning "Praktikant" would have
    #: been a no-op that the screen reported as success.
    #:
    #: It does not contradict this module's rejection of an `org_role` mirror
    #: column: that would have been a per-request copy of an IdP fact, written on
    #: a read path and stale in the direction that costs money. This is a foreign
    #: key an administrator writes deliberately, and nothing writes it on a read.
    role_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, index=True)
    #: Argon2id password hash for local password authentication (Community's
    #: only identity provider). NULL means this member has no password set yet
    #: (e.g., a member minted from a dev-login token, or one invited but not
    #: yet given a password by an administrator) and so cannot use
    #: `POST /auth/login` until one is set. Only the initial admin (created via
    #: /auth/setup) has this set automatically.
    #: Never log or expose this value. Password verification uses constant-time comparison.
    password_hash: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    #: When this member became a mandatory-2FA org_admin with no
    #: TotpCredential yet -- the grace-period clock (standalone 2FA design).
    #: Set by `roles/service.py`'s `assign_role` and `api/v1/auth.py`'s
    #: `password_setup`; cleared if the member is demoted away from
    #: org_admin without ever enrolling. NULL for anyone who has enrolled,
    #: was never mandatory, or has never held org_admin.
    totp_grace_started_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))

    #: The member's revocation epoch (migration 0162): a Community password
    #: session whose `auth_time` is not later than this is refused by
    #: `POST /auth/session/renew` and by a remembered-device refresh. Set by
    #: `oc8.auth.remember.revoke_all` (sign out everywhere, a new password, a
    #: second-factor reset, removal). NULL: never revoked.
    sessions_revoked_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))

    #: The person's own first-run welcome, shown by an edition that has one:
    #: 'pending' for a member created after migration 0106, 'completed' or
    #: 'skipped' once they finished or dismissed it. Separate from
    #: `organization.onboarding_status`, which is the organisation's setup.
    onboarding_status: Mapped[str] = mapped_column(
        Text, nullable=False, default="pending", server_default=text("'pending'")
    )

    #: The `role` claim of the last token this person was seen with, and when
    #: it was first seen with that value. Copied by the gate's upsert
    #: (`authz.scope._upsert_member`) only when it differs. Read ONLY where a
    #: run acts for this member with no token of theirs behind it (a personal
    #: agent's trigger run borrowing knowledge, spec A5 / ruling U4), and then
    #: only when `role_id` is NULL: an assigned role still replaces it. A
    #: change of the claim takes effect at the next sign-in.
    last_token_role: Mapped[str | None] = mapped_column(Text)
    last_token_role_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    #: When this person was last here with a sign-in of their own, at most a day behind
    #: (`authz.last_seen`). With nobody signed in, `last_token_role` counts for 30 days
    #: after it (`authz.off_request`), and NULL is not recent. Unlike `last_token_role_at`
    #: it moves when the role stays the same.
    last_seen_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))

    #: When this person was told what the end of the review changes for agents
    #: of their own personal department (`reach.ends_for_owner`), and when they
    #: were reminded: each happens once. As on the
    #: organisation for the administrators, who learn nothing of these.
    data_rights_review_told_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    data_rights_review_reminded_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True)
    )

    __table_args__ = (
        # Both partial: a soft-deleted member must not block re-enrolling the
        # same person, and `deleted_at IS NULL` is what makes the row that
        # matters the only one the uniqueness applies to.
        #
        # Two indexes and not one, because both columns are looked up: `subject`
        # by the HTTP door (the token has the string), `subject_uuid` by the
        # messenger door (the binding has the uuid). A collision on either one
        # would mean two rows claiming the same person, and the resolver would
        # pick whichever the planner returned first.
        Index(
            "uq_org_member_subject",
            "tenant_id",
            "subject",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
        Index(
            "uq_org_member_subject_uuid",
            "tenant_id",
            "subject_uuid",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
        CheckConstraint(
            "onboarding_status IN ('pending','completed','skipped')",
            name="ck_org_member_onboarding_status",
        ),
    )


class OrgMemberDepartment(Base, PkMixin, TenantMixin, TimestampMixin):
    """A seat: this person holds this seat-role IN this department."""

    __tablename__ = "org_member_department"

    member_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)
    department_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)
    #: 'dept_viewer' | 'dept_approver' -- and nothing else, enforced by the CHECK
    #: below and by migration 0046. Deliberately NOT a built-in role name: the
    #: closed vocabulary in `authz/permissions.SEAT_PERMISSIONS` is what stops a
    #: seat from carrying nine tenant-wide `:manage` grants, which is the flaw
    #: that killed both source designs.
    seat_role: Mapped[str] = mapped_column(Text, nullable=False)
    #: `org_member.id` of whoever granted it. Nullable because a seat written by
    #: the CLI has no member behind it, and inventing one would be a lie in the
    #: audit trail.
    granted_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    revoked_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    #: WRITE authority over Agent, in this ONE department. Independent of
    #: seat_role -- a dept_viewer may hold it, a dept_approver may not. Never a
    #: resource:action string: not in SEAT_PERMISSIONS, not in
    #: DEPARTMENT_SCOPABLE, not in DELEGATABLE_PERMISSIONS. Exists only as a
    #: column on a seat row.
    agent_manage: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false"), default=False
    )
    #: Manage the flows this ONE department owns, and their triggers: publish,
    #: archive, layout, cancel runs (migration 0183). The flow counterpart of
    #: `agent_manage`, and the same kind of thing: independent of seat_role,
    #: never a resource:action string -- `flow:manage` and `trigger:manage`
    #: stay tenant-wide and NEVER_DELEGATABLE. Read by `oc8.authz.flow_access`.
    flow_manage: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false"), default=False
    )

    __table_args__ = (
        CheckConstraint(
            "seat_role IN ('dept_viewer','dept_approver')",
            name="ck_org_member_department_seat_role",
        ),
        # One live seat per person per department. Partial on `revoked_at IS
        # NULL`, so the history of seats held and taken away stays queryable --
        # a plain unique constraint would force the revoke path to DELETE, which
        # is the audit answer this table exists to avoid.
        #
        # No `tenant_id` in the key, and that is safe rather than an oversight:
        # `member_id` is a uuidv7 primary key, so it belongs to exactly one
        # tenant already. Adding tenant_id would widen the key without
        # forbidding anything.
        Index(
            "uq_org_member_department_live",
            "member_id",
            "department_id",
            unique=True,
            postgresql_where=text("revoked_at IS NULL"),
        ),
    )


class TotpCredential(Base, PkMixin, TenantMixin, TimestampMixin):
    """One member's TOTP enrollment (standalone 2FA design). A separate table
    from `org_member`, not columns on it, so the secret ref and backup-code
    hashes stay out of the row every ordinary member query already touches.

    `secret_ref` names a row in the existing secret vault
    (`oc8.secrets.service.store_secret`/`resolve_secret`, `m.Secret`) -- the
    TOTP shared secret itself is never stored here, the same indirection
    `Credential.secret_refs` already uses for its own secret material.

    `enrolled_at` stays NULL until the first real code is confirmed
    (`POST /auth/totp/confirm`) -- an abandoned enrollment (a secret was
    generated and shown, but never confirmed) must never count as enrolled.
    """

    __tablename__ = "totp_credential"

    member_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, unique=True)
    secret_ref: Mapped[str] = mapped_column(Text, nullable=False)
    enrolled_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    #: List of {"hash": <argon2id>, "used_at": <iso datetime | None>}. Each
    #: hash is one-way (oc8.auth.password.hash_password) -- never needs
    #: decrypting back to plaintext, so no encrypted column type is used
    #: here at all, unlike secret_ref above.
    backup_codes: Mapped[list[dict[str, str | None]]] = mapped_column(
        JSONB, nullable=False, default=list
    )


class SecondFactor(Base, PkMixin, TenantMixin, TimestampMixin):
    """A second factor a member enrolled, other than TOTP (two-factor methods
    and policy design): one `email` row at most, and one row per passkey.

    TOTP keeps its own `totp_credential` row, and that row also holds the
    member's backup codes whatever their method: a member whose only method is
    email has a `totp_credential` row with `enrolled_at` NULL and no secret.
    """

    __tablename__ = "second_factor"

    member_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)
    method: Mapped[str] = mapped_column(Text, nullable=False)
    label: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default=text("''"))
    #: Method data: for email the confirmed address; for a passkey its
    #: credential id and public key (base64url), sign count and transports.
    data: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    last_used_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint("method IN ('email','passkey')", name="ck_second_factor_method"),
        # One email factor per member; passkeys may be several.
        Index(
            "uq_second_factor_member_email",
            "member_id",
            unique=True,
            postgresql_where=text("method = 'email'"),
        ),
        # A credential belongs to one member: never registered twice.
        Index(
            "uq_second_factor_passkey_credential",
            "tenant_id",
            text("(data->>'credential_id')"),
            unique=True,
            postgresql_where=text("method = 'passkey'"),
        ),
    )


class EmailOtpChallenge(Base, PkMixin, TenantMixin, TimestampMixin):
    """A six-digit code mailed to a member, stored Argon2id-hashed.

    `purpose` keeps an enrolment code from answering a login challenge and
    the other way round. `used_at` is set when the code is accepted, and also
    when a newer code replaces it or its mail could not be sent: only an
    unused, unexpired row can ever be accepted, and only five wrong attempts
    are allowed against it.
    """

    __tablename__ = "email_otp_challenge"

    member_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)
    purpose: Mapped[str] = mapped_column(Text, nullable=False)
    code_hash: Mapped[str] = mapped_column(Text, nullable=False)
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    used_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint("purpose IN ('enrol','login')", name="ck_email_otp_challenge_purpose"),
    )


class PasskeyChallenge(Base, PkMixin, TenantMixin, TimestampMixin):
    """The random challenge a passkey must sign, base64url-encoded.

    Bound to one member and one `purpose`, so a registration challenge never
    answers a sign-in. Valid for five minutes and spent on the first answer,
    right or wrong; asking for a new one spends the older ones.
    """

    __tablename__ = "passkey_challenge"

    member_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)
    purpose: Mapped[str] = mapped_column(Text, nullable=False)
    challenge: Mapped[str] = mapped_column(Text, nullable=False)
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint("purpose IN ('register','login')", name="ck_passkey_challenge_purpose"),
    )


class MemberSession(Base, PkMixin, TenantMixin, TimestampMixin):
    """One link of a device's "stay signed in" chain (`oc8.auth.remember`).

    The browser holds the raw remember token in an httpOnly cookie; only its
    SHA-256 is stored here. A refresh rotates it: this row is marked
    `rotated_at` and names its successor (`replaced_by`), a new row in the same
    `family_id` holds the next token. A family is one device's sign-in, so
    revoking it signs that device out, and a rotated token coming back after
    the grace means it was copied: the whole family is revoked.

    `password_fp` names the password the sign-in proved, so a refresh refuses
    once it changed. No role is stored: a refresh mints the role claim a
    password sign-in gets (`oc8.api.v1.auth.password_login_role`), so a
    privileged claim of one sign-in is never kept alive for weeks.
    """

    __tablename__ = "member_session"

    member_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)
    family_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)
    token_hash: Mapped[str] = mapped_column(Text, nullable=False)
    password_fp: Mapped[str | None] = mapped_column(Text)
    #: When the family's sign-in proved a second factor; NULL for a password
    #: alone (or `/auth/setup`). A refresh refuses a NULL family once the
    #: member owes a code, so enrolling a factor or switching the policy on
    #: does not leave a password-only device signed in.
    second_factor_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    #: A short label of the browser that signed in (at most 120 characters).
    user_agent: Mapped[str] = mapped_column(
        Text, nullable=False, default="", server_default=text("''")
    )
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_used_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    rotated_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    replaced_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    revoked_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (UniqueConstraint("token_hash", name="uq_member_session_token_hash"),)


class MemberDashboardLayout(Base, PkMixin, TenantMixin, TimestampMixin):
    """One member's own "My Work" grid arrangement -- widget positions,
    sizes, and per-widget config. Strictly personal: no sharing, no
    tenant-wide default, never read by anyone but the member who owns it
    (enforced entirely by scoping every query to `current_member.id`, the
    same ownership pattern `notifications.py`'s push subscriptions use --
    see that module's docstring).

    No `SoftDeleteMixin`: a layout carries no audit/compliance value once
    replaced, unlike an approval or a TOTP credential.
    """

    __tablename__ = "member_dashboard_layout"

    member_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, unique=True)
    widgets: Mapped[list[dict]] = mapped_column(JSONB, nullable=False, default=list)
    template_id: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)


class DashboardPreset(Base, PkMixin, TenantMixin, TimestampMixin):
    """A member-saved "My Work" arrangement, offered back in `TemplatePicker`
    alongside the built-in templates -- unlike `MemberDashboardLayout` above
    (the member's one ACTIVE arrangement), this is a named, inert snapshot
    that can be picked from repeatedly, by its creator (`scope="personal"`)
    or, if the creator held `settings:manage` at save time, by the whole
    tenant (`scope="tenant"`; see `dashboard.py::post_preset`'s permission
    check -- there is no ongoing gate on this table itself).

    No `SoftDeleteMixin`: deleting a preset is meant to be permanent, the
    same call a member makes cleaning up their own saved views.
    """

    __tablename__ = "dashboard_preset"

    member_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    widgets: Mapped[list[dict]] = mapped_column(JSONB, nullable=False, default=list)
    scope: Mapped[str] = mapped_column(Text, nullable=False, default="personal")

    __table_args__ = (
        CheckConstraint("scope IN ('personal','tenant')", name="ck_dashboard_preset_scope"),
    )
