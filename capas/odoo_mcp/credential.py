"""Credential-type test for odoo_login (unified credentials framework).

The cheapest real proof the login works: Odoo's `common.authenticate`
RPC (called here over the JSON-RPC 2 transport at /jsonrpc, the
JSON-RPC-shaped equivalent of the XML-RPC `xmlrpc/2/common` endpoint) --
which takes an API key as well as a password, like the bridge this plugin
launches (mcp_bridge/). Without this, the Credentials page's
"Test" button had no `validate_entry_point` to run at all --
`test_credential()` (oc8.credentials.service) short-circuits to
`last_test_ok = True` for a type that declares none, so it reported "all
good" unconditionally regardless of whether the login actually worked.

Deliberately NOT `/web/session/authenticate` (the interactive web-session
login): Odoo refuses an API key there by design -- it accepts a real
password only -- so a validate function built on it reports "Access
Denied" for every API-key credential even a fully working one, as
happened live 2026-08-26 immediately after this file's first version
shipped. `common.authenticate` is what both the API-key AND the
password auth paths this plugin supports actually succeed or fail
against, so it is the one call whose verdict matches real usage.

A login that reaches Odoo directly (`access`) is checked as the bridge logs
in there (mcp_bridge/direct_backend.py): on Odoo 19 and later an API key acts
as whoever it belongs to, so a key of another user is refused; and without an
area the login is of no use to an agent, which is said here rather than at
its first call.
"""

from __future__ import annotations

import asyncio
import json
import re
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Any

import httpx
from opentelemetry.instrumentation.utils import suppress_http_instrumentation

# This plugin ships with the core and runs in its process, so it uses the
# core's outbound guard rather than carrying a second copy of the block-list.
from oc8.credentials.errors import CredentialCheckFailed
from oc8.net.outbound import (
    OutboundBlocked,
    PinnedTransport,
    base_url_has_login,
    guard_outbound_url,
)

_TIMEOUT = 15.0


#: One wording for every refusal of the address: whoever types names in must
#: not learn from the answer which of them exist in the operator's network.
_ADDRESS_REFUSED = (
    "oc8 does not connect to this address: it cannot be found, or it is internal. The operator "
    "of oc8 can allow an internal address with OC8_OUTBOUND_ALLOWED_PRIVATE."
)


def _is_direct(values: dict[str, str]) -> bool:
    return (values.get("access") or "").strip() == "direct"


def _refused_address(values: dict[str, str]) -> CredentialCheckFailed:
    """The agents' calls need the operator's entry on the direct way only."""
    if _is_direct(values):
        return CredentialCheckFailed(_ADDRESS_REFUSED, reason="address_refused")
    return CredentialCheckFailed(
        "The Odoo address is not reachable from here", reason="unreachable"
    )


#: What of the areas opens a model at all, in short. The bridge decides, in
#: mcp_bridge/policy.py, which cannot be imported here: the core loads this
#: file alone, and `mcp_bridge` is a name several capas use. A test compares.
_AREAS = frozenset(
    f"area_{name}"
    for name in (
        *("contacts", "crm", "sales", "helpdesk", "project"),
        *("products", "calendar", "activities", "files"),
    )
)
_LEVELS = ("read", "write", "delete")
_MODEL_NAME = re.compile(r"[a-z0-9_]+(?:\.[a-z0-9_]+)*")
_NEVER = re.compile(
    r"(?:ir|base|base_import|res\.users|ai|iap|payment|fetchmail|mcp|bus)\..*"
    r"|(?:auth|res\.groups|res\.config|res\.device).*"
    r"|(?:certificate|account_edi_proxy_client|change\.password)\..*|l10n_\w+\.certificate.*"
    r"|(?:google|microsoft)\..*credentials.*"
    r"|mail\.(?:ice\.server|partner\.device|push(?:\..*)?)"
    r"|account\.online\.link|amazon\.account|calendar\.provider\.config|whatsapp\.account"
    r"|l10n_ar\.afipws\.connection|l10n_eg_edi\.thumb\.drive"
)
_NOT_NEVER = frozenset({"ir.attachment", "ir.model"})


def _opens(name: str) -> bool:
    if name in _AREAS or name in _NOT_NEVER:
        return True
    if name.startswith("area_") or not _MODEL_NAME.fullmatch(name):
        return False
    return not _NEVER.fullmatch(name)


def opens_something(chosen: str) -> bool:
    """Whether any entry of the login's areas opens a model on the direct way."""
    try:
        entries = json.loads(chosen)
    except (ValueError, RecursionError):
        return False
    return isinstance(entries, dict) and any(
        level in _LEVELS and _opens(name) for name, level in entries.items()
    )


async def validate_odoo_login(values: dict[str, str], *, address_refused: bool = False) -> str:
    """Check the login; return the user name it authenticated as.
    `address_refused`: the core's guard has refused the address already. Say
    what to do about it on the direct way; the core has words for the rest."""
    if address_refused:
        if _is_direct(values):
            raise _refused_address(values)
        raise CredentialCheckFailed(None, reason="unreachable")
    url = (values.get("url") or "").rstrip("/")
    database = values.get("database") or ""
    username = values.get("username") or ""
    password = values.get("password") or ""
    if not url:
        raise CredentialCheckFailed("url is required", reason="invalid")
    if not database:
        raise CredentialCheckFailed("database is required", reason="invalid")
    if not username:
        raise CredentialCheckFailed("username is required", reason="invalid")
    if not password:
        raise CredentialCheckFailed("password is required", reason="invalid")

    payload = {
        "jsonrpc": "2.0",
        "method": "call",
        "params": {
            "service": "common",
            "method": "authenticate",
            "args": [database, username, password, {}],
        },
    }
    # Resolve once, refuse internal addresses, then connect to exactly that
    # address (Host header and TLS name unchanged): a second lookup at connect
    # time could answer differently (DNS rebinding).
    try:
        ip = await asyncio.to_thread(guard_outbound_url, url)
    except OutboundBlocked as exc:
        raise _refused_address(values) from exc
    async with httpx.AsyncClient(
        timeout=_TIMEOUT,
        transport=PinnedTransport(ip),
        follow_redirects=False,
        # As the bridge: nothing Odoo hands out is sent back.
        cookies=CookieJar(DefaultCookiePolicy(allowed_domains=[])),
    ) as client:
        if _is_direct(values):
            # No trace of these requests: it would carry the address.
            with suppress_http_instrumentation():
                await _DirectCheck(client, url, database, username).run(password)
            if not opens_something(values.get("models") or ""):
                raise CredentialCheckFailed(
                    "The login works, but no area is chosen yet that agents can use. Choose at "
                    "least one area.",
                    reason="nothing_allowed",
                )
            return username
        try:
            resp = await client.post(f"{url}/jsonrpc", json=payload)
        except httpx.HTTPError as exc:
            raise CredentialCheckFailed(
                "could not reach the Odoo server", reason="unreachable"
            ) from exc
    # Error text below is fixed wording: an upstream body or URL is never
    # copied into a message a person will read.
    if resp.status_code in (401, 403):
        raise _refused_before_odoo(resp.status_code)
    if resp.status_code != 200:
        raise CredentialCheckFailed(f"Odoo answered with HTTP {resp.status_code}", reason="invalid")
    try:
        data = resp.json()
    except ValueError as exc:
        raise CredentialCheckFailed(
            "Odoo did not answer with a JSON-RPC response", reason="invalid"
        ) from exc
    if not isinstance(data, dict):
        raise CredentialCheckFailed(
            "Odoo did not answer with a JSON-RPC response", reason="invalid"
        )
    error = data.get("error")
    if error is not None:
        detail = error.get("data", {}).get("message") if isinstance(error, dict) else None
        if isinstance(detail, str) and "access denied" in detail.lower():
            raise CredentialCheckFailed("Odoo rejected this login: Access Denied", reason="auth")
        # Its database being away comes as such an answer too.
        raise _unclear()
    # common.authenticate returns the uid (truthy int) on success, or the
    # bare literal `false` on bad credentials -- never an error envelope.
    if not data.get("result"):
        raise CredentialCheckFailed(
            "Odoo rejected this login: invalid username, password, or API key", reason="auth"
        )
    return username


#: What an HTTP header can carry: every API key, and any database name.
_HEADER_SAFE = re.compile(r"[\x21-\x7e]+")
_REFUSED = "Odoo rejected this login: invalid username, password, or API key"


class _NotServed(Exception):
    """This Odoo has no such address."""


class _DirectCheck:
    """The bridge's own way in, step by step, with the core's outbound guard.
    A second copy because the bridge runs in a process without oc8."""

    def __init__(self, client: httpx.AsyncClient, url: str, database: str, username: str) -> None:
        self._client = client
        self._url = url
        self._database = database.strip()
        self._username = username.strip()

    async def run(self, secret: str) -> None:
        if base_url_has_login(self._url):
            raise CredentialCheckFailed(
                "The Odoo address must not contain a login", reason="invalid"
            )
        if not _HEADER_SAFE.fullmatch(self._database):
            raise CredentialCheckFailed("The database name is not valid", reason="invalid")
        has_jsonrpc, major = await self._version()
        if major >= 19 and await self._key_is_the_users(secret.strip(), has_jsonrpc):
            return
        if not has_jsonrpc:
            if major < 19:
                raise CredentialCheckFailed(
                    "This Odoo does not answer at /jsonrpc, which is the only way to reach a "
                    "version before 19 directly. Check the firewall or proxy in front of Odoo.",
                    reason="unreachable",
                )
            raise CredentialCheckFailed(
                "This Odoo does not take a password here. Enter an API key.", reason="auth"
            )
        # Pasted with a blank or a line break, it works in the bridge too.
        for given in dict.fromkeys((secret, secret.strip())):
            if await self._authenticate(given) is not None:
                return
        raise CredentialCheckFailed(_REFUSED, reason="auth")

    async def _version(self) -> tuple[bool, int]:
        """Whether there is `/jsonrpc`, and Odoo's major version."""
        has_jsonrpc = True
        try:
            info = await self._jsonrpc("/jsonrpc", {"service": "common", "method": "version"})
        except _NotServed:
            has_jsonrpc = False
            try:
                info = await self._jsonrpc("/web/webclient/version_info", {})
            except _NotServed:
                info = None
        version = info.get("server_version_info") if isinstance(info, dict) else None
        first = str(version[0]) if isinstance(version, list) and version else ""
        # Odoo Online has "saas~18" there.
        major = re.fullmatch(r"(?:saas~)?([0-9]{1,4})", first)
        if major is None:
            raise CredentialCheckFailed("No Odoo answers at this address", reason="unreachable")
        return has_jsonrpc, int(major[1])

    async def _key_is_the_users(self, key: str, has_jsonrpc: bool) -> bool:
        """False when JSON-2 does not take the secret: it may be a password."""
        if not _HEADER_SAFE.fullmatch(key):
            return False
        answer = await self._json2("context_get", {}, key)
        if answer.status_code in (401, 404):
            return False
        context = _json(answer) if answer.status_code == 200 else None
        uid = _user_id(context.get("uid")) if isinstance(context, dict) else None
        if uid is None:
            raise _unclear()
        if has_jsonrpc:
            is_user = await self._authenticate(key) == uid
        else:
            is_user = await self._login_name(uid, key) == self._username
        if not is_user:
            raise CredentialCheckFailed(
                "The API key belongs to another user than the user entered here. Enter the user "
                "the key was made for.",
                reason="auth",
            )
        return True

    async def _login_name(self, uid: int, key: str) -> str:
        answer = await self._json2("read", {"ids": [uid], "fields": ["login"]}, key)
        rows = _json(answer) if answer.status_code == 200 else None
        row = rows[0] if isinstance(rows, list) and len(rows) == 1 else None
        name = row.get("login") if isinstance(row, dict) and row.get("id") == uid else None
        if not isinstance(name, str) or not name.strip():
            raise CredentialCheckFailed(
                "oc8 could not check which user the API key belongs to. In Odoo, the user needs "
                "the right to read their own user record.",
                reason="auth",
            )
        return name.strip()

    async def _authenticate(self, secret: str) -> int | None:
        """None when Odoo does not take the secret for this user."""
        args = [self._database, self._username, secret, {}]
        params = {"service": "common", "method": "authenticate", "args": args}
        return _user_id(await self._jsonrpc("/jsonrpc", params))

    async def _json2(self, method: str, payload: dict[str, Any], key: str) -> httpx.Response:
        headers = {"Authorization": f"bearer {key}"}
        return await self._post(f"/json/2/res.users/{method}", payload, headers)

    async def _jsonrpc(self, path: str, params: dict[str, Any]) -> Any:
        """The result; None also when Odoo denies access."""
        params = {"args": [], **params} if params else {}
        payload = {"jsonrpc": "2.0", "method": "call", "params": params}
        answer = await self._post(path, payload, {})
        if answer.status_code == 404:
            raise _NotServed
        if answer.status_code in (401, 403):
            raise _refused_before_odoo(answer.status_code)
        if answer.status_code != 200:
            raise CredentialCheckFailed(
                f"Odoo answered with HTTP {answer.status_code}", reason="invalid"
            )
        body = _json(answer)
        if not isinstance(body, dict):
            raise CredentialCheckFailed(
                "Odoo did not answer with a JSON-RPC response", reason="invalid"
            )
        error = body.get("error")
        if error is None:
            return body.get("result")
        data = error.get("data") if isinstance(error, dict) else None
        name = data.get("name") if isinstance(data, dict) else None
        if isinstance(name, str) and name.rpartition(".")[2] == "AccessDenied":
            return None
        raise _unclear()

    async def _post(
        self, path: str, payload: dict[str, Any], headers: dict[str, str]
    ) -> httpx.Response:
        # Behind one address there may be several databases.
        headers = {**headers, "X-Odoo-Database": self._database}
        try:
            return await self._client.post(f"{self._url}{path}", json=payload, headers=headers)
        except httpx.HTTPError as exc:
            raise CredentialCheckFailed(
                "could not reach the Odoo server", reason="unreachable"
            ) from exc


def _refused_before_odoo(status: int) -> CredentialCheckFailed:
    """For a 401 or 403 at `/jsonrpc`, where Odoo itself answers 200, also to a
    wrong login."""
    return CredentialCheckFailed(
        f"The request was refused before it reached Odoo (HTTP {status}). Check the firewall or "
        "proxy in front of Odoo.",
        reason="unreachable",
    )


def _unclear() -> CredentialCheckFailed:
    return CredentialCheckFailed(
        "Odoo could not check the login. Check the database name, and whether Odoo itself works.",
        reason="invalid",
    )


def _json(answer: httpx.Response) -> Any:
    try:
        return answer.json()
    except ValueError:
        return None


def _user_id(value: Any) -> int | None:
    is_id = isinstance(value, int) and not isinstance(value, bool) and value > 0
    return value if is_id else None
