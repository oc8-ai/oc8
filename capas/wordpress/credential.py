"""The connection test for a `wordpress_site` login: ask WordPress who the
application password belongs to, and change nothing.

Runs in the core process, under core's outbound rule for an address a person
typed, as odoo's and qdrant's checks do: the host is resolved once, every
address it resolves to must pass `guard_outbound_url` (loopback and private
addresses only where the operator allowed them, OC8_OUTBOUND_ALLOWED_PRIVATE),
and the check connects to exactly that address through `PinnedTransport`.
Redirects are never followed.

The HTTP work is `mcp_bridge/client.py`, loaded by path under a name of its
own (`oc8_capa_wordpress_client`), so it never collides with another capa's
`mcp_bridge` package in `sys.modules`. The login is handed to the client
directly: the core process's environment is never read or written.

Failures are worded here, one fixed text per kind: WordPress's own message, a
redirect target or a network error is never shown, since any of them could
describe an internal service.
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx

from oc8.credentials.errors import CredentialCheckFailed
from oc8.net.outbound import OutboundBlocked, PinnedTransport, guard_outbound_url, resolve_ips

_MODULE = "oc8_capa_wordpress_client"
#: How a host name is resolved; the tests answer with fixed addresses.
_resolve: Callable[[str], list[str]] = resolve_ips
#: The transport under `PinnedTransport`; None is the real network.
_inner: httpx.AsyncBaseTransport | None = None

_NOT_REACHABLE = "The WordPress site is not reachable from here."
#: Fixed wording per client error code.
_BY_CODE: dict[str, tuple[str, str]] = {
    "no_url": ("Enter the site address.", "invalid"),
    "bad_url": (
        "The site address must be the site's full https:// address, without a username "
        "or password in it.",
        "invalid",
    ),
    "not_configured": ("Enter the WordPress username and application password.", "auth"),
    "unreachable": (_NOT_REACHABLE, "unreachable"),
    "redirect": (
        "The site redirected the check. Enter the site's own address "
        "(Settings → General → Site Address).",
        "unreachable",
    ),
}
#: Fixed wording per HTTP status.
_BY_STATUS: dict[int, tuple[str, str]] = {
    401: ("WordPress rejected the username or application password.", "auth"),
    403: (
        "WordPress refused this user. Use a user that may edit content "
        "(Editor or Administrator) and its own application password.",
        "auth",
    ),
    404: (
        "No WordPress REST API answered at this address. Check the site address.",
        "invalid",
    ),
}
_NOT_WORDPRESS = (
    "The address did not answer like a WordPress site. Check the site address.",
    "invalid",
)


def _load_client() -> ModuleType:
    loaded = sys.modules.get(_MODULE)
    if loaded is not None:
        return loaded
    path = Path(__file__).resolve().parent / "mcp_bridge" / "client.py"
    spec = importlib.util.spec_from_file_location(_MODULE, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[_MODULE] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        del sys.modules[_MODULE]
        raise
    return module


def _failure(code: str | None, status: int | None) -> CredentialCheckFailed:
    if status is not None and status in _BY_STATUS:
        text, reason = _BY_STATUS[status]
    elif status is not None and status >= 500:
        text, reason = (
            f"The WordPress site answered with a server error (HTTP {status}). Try again later.",
            "unreachable",
        )
    elif status is not None:
        text, reason = f"WordPress answered the check with HTTP {status}.", "invalid"
    elif code in _BY_CODE:
        text, reason = _BY_CODE[code]
    else:
        text, reason = _NOT_WORDPRESS
    # Only the client's own codes are logged: WordPress's code is upstream text.
    own = code if code in _BY_CODE else "-"
    return CredentialCheckFailed(text, reason=reason, internal=f"wordpress {own} {status}")


def _label(me: Mapping[str, Any], username: str) -> str:
    name = str(me.get("name") or me.get("slug") or username).strip() or username
    roles = me.get("roles")
    shown = [str(role) for role in roles if role] if isinstance(roles, list) else []
    return f"{name} ({', '.join(shown)})" if shown else name


async def validate_wordpress_site(values: dict[str, str]) -> str:
    """Passes when WordPress accepts the application password, and says who
    it signed in as, with the user's roles: core shows that beside the
    passed check."""
    client = _load_client()
    try:
        login = client.checked_login(
            client.Login(
                url=str(values.get("url") or ""),
                username=str(values.get("username") or ""),
                password=str(values.get("application_password") or ""),
            )
        )
    except client.WordPressError as exc:
        raise _failure(exc.code, None) from None
    try:
        ip = await asyncio.to_thread(guard_outbound_url, login.url, _resolve)
    except OutboundBlocked:
        raise CredentialCheckFailed(
            _NOT_REACHABLE, reason="unreachable", internal="wordpress outbound refused"
        ) from None
    try:
        me = await client.check_login(login, http_transport=PinnedTransport(ip, inner=_inner))
    except client.WordPressError as exc:
        raise _failure(exc.code, exc.status) from None
    return _label(me, login.username)
