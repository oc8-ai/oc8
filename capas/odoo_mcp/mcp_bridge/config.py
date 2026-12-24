"""The connection's settings, as the core hands them to the bridge process.

The core resolves the login before launch and passes it in the environment.
It sets ODOO_API_KEY and ODOO_PASSWORD to the same secret, because it does not
know which of the two the operator entered; `module_backend` finds out.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

from mcp_bridge.errors import OdooNotConfigured

URL_ENV = "ODOO_URL"
DATABASE_ENV = "ODOO_DB"
LOGIN_ENV = "ODOO_USER"
PASSWORD_ENV = "ODOO_PASSWORD"
API_KEY_ENV = "ODOO_API_KEY"

#: The database name also travels in a request header.
_DATABASE = re.compile(r"[\x21-\x7e]+")


@dataclass(frozen=True, slots=True, repr=False)
class BridgeConfig:
    """`repr` stays the bare object form: nothing in here belongs in a log."""

    url: str
    database: str
    login: str
    password: str
    api_key: str


def from_env(env: Mapping[str, str]) -> BridgeConfig:
    """Read the settings; raise `OdooNotConfigured` when they cannot work.
    Private addresses and plain http are fine: Odoo often runs in the LAN."""
    database = env.get(DATABASE_ENV, "").strip()
    password = env.get(PASSWORD_ENV, "")
    api_key = env.get(API_KEY_ENV, "").strip()
    url = _address(env.get(URL_ENV, ""))
    if not database:
        raise _not_configured("The Odoo database name is missing.")
    if not _DATABASE.fullmatch(database):
        raise _not_configured("The Odoo database name is not valid.")
    if not password.strip() and not api_key:
        raise _not_configured("The Odoo API key or password is missing.")
    return BridgeConfig(
        url=url,
        database=database,
        login=env.get(LOGIN_ENV, "").strip(),
        password=password,
        api_key=api_key,
    )


def _address(raw: str) -> str:
    url = raw.strip().rstrip("/")
    if not url:
        raise _not_configured("The Odoo address is missing.")
    if not url.lower().startswith(("http://", "https://")):
        raise _not_configured("The Odoo address must start with https:// or http://.")
    usable = False
    try:
        parts = urlsplit(url)
        _ = parts.port  # raises ValueError when it is not a port number
        httpx.URL(url)
        usable = bool(parts.hostname) and not (parts.query or parts.fragment)
        usable = usable and "@" not in parts.netloc
    except (ValueError, httpx.InvalidURL):
        pass
    # Raised outside the except block, so nothing naming the address is chained.
    if not usable:
        raise _not_configured(
            "The Odoo address is not valid. Enter only the address of the Odoo server, "
            "without a login or parameters."
        )
    return url


def _not_configured(message: str) -> OdooNotConfigured:
    return OdooNotConfigured(f"{message} Correct it in the Odoo login in oc8.")
