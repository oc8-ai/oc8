"""The connection test for a `wordpress_site` login: ask WordPress who the
application password belongs to, and change nothing.

Runs in the core process. The HTTP work is `mcp_bridge/client.py`, loaded by
path under a name of its own (`oc8_capa_wordpress_client`), so it never
collides with another capa's `mcp_bridge` package in `sys.modules`. The login
is handed to the client directly: the core process's environment is never
read or written.
"""

from __future__ import annotations

import importlib.util
import sys
from collections.abc import Mapping
from pathlib import Path
from types import ModuleType
from typing import Any

from oc8.credentials.errors import CredentialCheckFailed

_MODULE = "oc8_capa_wordpress_client"
#: Client error codes that say the site could not be reached at all, as
#: opposed to the login being wrong or the address unusable.
_UNREACHABLE = frozenset({"unreachable", "redirect"})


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


def _reason(code: str | None, status: int | None) -> str:
    # A missing username or password (`not_configured`) is a login problem;
    # a missing or unusable site address (`no_url`, `bad_url`) falls through
    # to "invalid", as a URL problem.
    if status in (401, 403) or code == "not_configured":
        return "auth"
    if code in _UNREACHABLE or (status is not None and status >= 500):
        return "unreachable"
    return "invalid"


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
    username = str(values.get("username") or "")
    login = client.Login(
        url=str(values.get("url") or ""),
        username=username,
        password=str(values.get("application_password") or ""),
    )
    try:
        me = await client.check_login(login)
    except client.WordPressError as exc:
        # The client already words the failure without the password or the
        # Basic token, so its text is safe to show.
        raise CredentialCheckFailed(str(exc), reason=_reason(exc.code, exc.status)) from None
    return _label(me, username.strip())
