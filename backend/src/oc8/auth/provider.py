"""Identity providers.

The control plane depends only on the ``IdentityProvider`` interface. Community
ships exactly one implementation: the dev provider, which mints/verifies its
own HS256 JWTs for the built-in password/local login flow.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Mapping
from typing import Any, Final, Protocol, cast

import jwt

from oc8.auth.principal import Principal, PrincipalKind
from oc8.config import get_settings

#: Whom oc8 issued a token to, by id (`Principal.member_id`).
MEMBER_CLAIM: Final = "member"


class IdentityProvider(Protocol):
    def mint(
        self,
        *,
        tenant_id: uuid.UUID,
        subject: str,
        role: str,
        kind: PrincipalKind = "operator",
        scopes: list[str] | None = None,
    ) -> str: ...

    def verify(self, token: str) -> Principal: ...

    def logout_url(self) -> str | None:
        """Optional: an external SSO endpoint to redirect to on logout.

        Returns None if the provider has no external session to terminate.
        """
        ...


class InvalidToken(Exception):
    pass


def _email_claim(data: Mapping[str, Any]) -> str | None:
    value = data.get("email")
    return value.strip() if isinstance(value, str) and value.strip() else None


def _seconds(claim: Any) -> int | None:
    return int(claim) if isinstance(claim, int | float) and claim > 0 else None


def with_start(principal: Principal, token: str) -> Principal:
    """`principal` as its provider verified it from `token`, with the start of the sign-in.

    A provider that names none is an outside directory: whoever gets a new token there is
    still let in by it, so the token's own issue counts, not the sign-in behind it."""
    if principal.started_at is None:
        try:
            # Read again, not verified again: the provider just did.
            claims = jwt.decode(token, options={"verify_signature": False})
        except jwt.PyJWTError:
            return principal
        principal.started_at = _seconds(claims.get("iat"))
    return principal


def _principal_from_claims(data: Mapping[str, Any]) -> Principal:
    try:
        return Principal(
            subject=cast(str, data["sub"]),
            tenant_id=uuid.UUID(cast(str, data["tenant_id"])),
            role=cast(str, data["role"]),
            kind=cast(PrincipalKind, data.get("kind", "operator")),
            scopes=cast(list[str], data.get("scopes", [])),
            email=_email_claim(data),
        )
    except (KeyError, ValueError) as exc:
        raise InvalidToken("malformed claims") from exc


class DevIdentityProvider:
    """Signs short-lived HS256 tokens carrying the tenant claim."""

    def mint(
        self,
        *,
        tenant_id: uuid.UUID,
        subject: str,
        role: str,
        kind: PrincipalKind = "operator",
        scopes: list[str] | None = None,
        auth_time: int | None = None,
        password_fp: str | None = None,
        member_id: uuid.UUID | None = None,
    ) -> str:
        """`member_id` is whom an operator's token is for: it is good for that member under
        that `subject` only (`authz.sign_in`).

        `auth_time` is when this session chain started: now for a fresh
        sign-in, carried over unchanged by a renewal, which is what caps the
        chain. A remembered-device refresh (`POST /auth/session/refresh`)
        also starts a new chain, without the password being typed again --
        so `auth_time` is NOT "when the password was last proved", and a
        future step-up check must not rely on it."""
        settings = get_settings()
        now = dt.datetime.now(tz=dt.UTC)
        payload = {
            "sub": subject,
            "tenant_id": str(tenant_id),
            "role": role,
            "kind": kind,
            "scopes": scopes or [],
            "iat": int(now.timestamp()),
            "auth_time": auth_time if auth_time is not None else int(now.timestamp()),
            **({"pwd": password_fp} if password_fp else {}),
            **({MEMBER_CLAIM: str(member_id)} if member_id is not None else {}),
            "exp": int((now + dt.timedelta(seconds=settings.jwt_ttl_seconds)).timestamp()),
        }
        return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_alg)

    def verify(self, token: str) -> Principal:
        settings = get_settings()
        try:
            data = jwt.decode(token, settings.jwt_secret, algorithms=[settings.jwt_alg])
        except jwt.PyJWTError as exc:
            raise InvalidToken(str(exc)) from exc
        principal = _principal_from_claims(data)
        # A renewal carries `auth_time` over: the same sign-in goes on.
        principal.started_at = _seconds(data.get("auth_time")) or _seconds(data.get("iat"))
        if MEMBER_CLAIM in data:
            try:
                principal.member_id = uuid.UUID(str(data[MEMBER_CLAIM]))
            except ValueError as exc:
                raise InvalidToken("malformed claims") from exc
        elif principal.kind == "operator" and not settings.is_dev:
            # From before 0.92.0: it names an address, which may be somebody else's by now.
            # Whoever has it signs in again, or their remembered device does so for them. A
            # development login has no member to name.
            raise InvalidToken("names no member")
        return principal

    def logout_url(self) -> str | None:
        """Community has no external SSO session to terminate."""
        return None


_dev_provider: IdentityProvider = DevIdentityProvider()


def mint_password_session(
    *,
    tenant_id: uuid.UUID,
    member_id: uuid.UUID,
    subject: str,
    role: str,
    password_hash: str | None,
    auth_time: int | None = None,
    scopes: list[str] | None = None,
) -> str:
    """An operator's token for a member who proved their password: a full session, or with
    `scopes` the one step of a sign-in it is for. `member_id` and `subject` come out of one
    read of the member: where the address changes meanwhile, the token is good for nobody.

    With the Community provider it names the member's password hash (see
    `password_fingerprint`), which `POST /auth/session/renew` requires; an
    edition's own provider mints its plain token and renews its own way.
    """
    from oc8.auth.password import password_fingerprint

    provider = get_identity_provider()
    if isinstance(provider, DevIdentityProvider):
        return provider.mint(
            tenant_id=tenant_id,
            subject=subject,
            role=role,
            scopes=scopes,
            auth_time=auth_time,
            password_fp=password_fingerprint(password_hash) if password_hash else None,
            member_id=member_id,
        )
    return provider.mint(tenant_id=tenant_id, subject=subject, role=role, scopes=scopes)


def get_identity_provider() -> IdentityProvider:
    """Community ships exactly one identity provider: the dev/password one."""
    return _dev_provider


def set_identity_provider(provider: IdentityProvider) -> None:
    global _dev_provider
    _dev_provider = provider
