"""OAuth client errors (tech-spec §11.2 connector framework, §12.3 secret store)."""

from __future__ import annotations


class OAuthError(Exception):
    """Base for every OAuth-client failure."""


class OAuthNotConfigured(OAuthError):
    """Neither tenant nor platform client credentials are configured."""


class OAuthStateInvalid(OAuthError):
    """The callback's `state` is unknown, expired, or already consumed."""


class OAuthExchangeFailed(OAuthError):
    """The provider rejected a code exchange or refresh."""


class OAuthReauthRequired(OAuthError):
    """The refresh token is dead — the user must re-authorize."""


class OAuthAccountUnresolved(OAuthError):
    """The provider gave no stable, verified identity for the connected account."""


class OAuthTenantMismatch(OAuthError):
    """A single-tenant app registration was used on the multi-tenant endpoint
    (Microsoft AADSTS50194)."""


class OAuthConsentRequired(OAuthReauthRequired):
    """The provider wants an administrator's consent before this account may
    grant the requested access (Microsoft AADSTS65001/AADSTS90094)."""


class OAuthBusy(OAuthError):
    """Somebody else is renewing the token, or there is no free connection to the
    database to renew it with. Nothing is wrong with the connection: try again."""
