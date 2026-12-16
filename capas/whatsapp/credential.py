"""The connection test for a `whatsapp_cloud` login: read the phone number
the login names (`GET /{phone_number_id}?fields=display_phone_number,
verified_name,quality_rating`) and send nothing.

Runs in the core process, under core's outbound rule, as wordpress's check
does: Meta's API host is resolved once, every address it resolves to must
pass `guard_outbound_url`, and the check connects to exactly that address
through `PinnedTransport`. Redirects are never followed.

The HTTP work is `mcp_bridge/client.py`, loaded by path under a name of its
own (`oc8_capa_whatsapp_client`, shared with `events/source.py`), so it never
collides with another capa's `mcp_bridge` package in `sys.modules`. The login
is handed to the client directly: the core process's environment is never
read or written.

Failures are worded here, one fixed text per client error code: Meta's own
`message` / `error_user_msg`, a redirect target and the token are never
shown.
"""

from __future__ import annotations

import asyncio
import importlib.util
import re
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx

from oc8.credentials.errors import CredentialCheckFailed
from oc8.net.outbound import OutboundBlocked, PinnedTransport, guard_outbound_url, resolve_ips

_MODULE = "oc8_capa_whatsapp_client"
#: How a host name is resolved; the tests answer with fixed addresses.
_resolve: Callable[[str], list[str]] = resolve_ips
#: The transport under `PinnedTransport`; None is the real network.
_inner: httpx.AsyncBaseTransport | None = None

_NOT_REACHABLE = "WhatsApp's API is not reachable from here. Try again later."
#: Fixed wording per client error code: (text, reason).
_BY_CODE: dict[str, tuple[str, str]] = {
    "auth": (
        "Meta refused the access token. Use a permanent token of a system user with the "
        "whatsapp_business_messaging and whatsapp_business_management permissions.",
        "auth",
    ),
    "not_found": (
        "Meta does not know this phone number ID, or the token may not use it. Check the "
        "phone number ID under WhatsApp → API Setup.",
        "invalid",
    ),
    "bad_request": (
        "Meta rejected the check. Check the phone number ID under WhatsApp → API Setup.",
        "invalid",
    ),
    "rate_limited": ("Meta is limiting requests right now. Try again later.", "unreachable"),
    "unreachable": (_NOT_REACHABLE, "unreachable"),
}
_CONTROL = re.compile(r"[\x00-\x1f\x7f\u2028\u2029]")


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


def _failure(code: str) -> CredentialCheckFailed:
    text, reason = _BY_CODE.get(code, _BY_CODE["bad_request"])
    own = code if code in _BY_CODE else "-"
    return CredentialCheckFailed(text, reason=reason, internal=f"whatsapp {own}")


def _shown(value: Any) -> str:
    return " ".join(_CONTROL.sub(" ", str(value or "")).split())[:100]


def _label(number: Mapping[str, Any]) -> str:
    display = _shown(number.get("display_phone_number"))
    name = _shown(number.get("verified_name"))
    rating = _shown(number.get("quality_rating"))
    label = f"{name} ({display})" if name and display else name or display or "WhatsApp number"
    return f"{label}, quality {rating.lower()}" if rating else label


async def validate_whatsapp_cloud(values: dict[str, str]) -> str:
    """Passes when Meta answers for the phone number with the token, and
    names its verified name and display number: core shows that beside the
    passed check."""
    client = _load_client()
    phone_number_id = str(values.get("phone_number_id") or "").strip()
    waba_id = str(values.get("waba_id") or "").strip()
    token = str(values.get("access_token") or "").strip()
    if not client.GRAPH_ID.fullmatch(phone_number_id):
        raise CredentialCheckFailed(
            "Enter the phone number ID from WhatsApp → API Setup (digits only).",
            reason="invalid",
        )
    if not client.GRAPH_ID.fullmatch(waba_id):
        raise CredentialCheckFailed(
            "Enter the WhatsApp Business Account ID from WhatsApp → API Setup (digits only).",
            reason="invalid",
        )
    if not token:
        raise CredentialCheckFailed("Enter the access token.", reason="auth")
    try:
        ip = await asyncio.to_thread(guard_outbound_url, client.API, _resolve)
    except OutboundBlocked:
        raise CredentialCheckFailed(
            _NOT_REACHABLE, reason="unreachable", internal="whatsapp outbound refused"
        ) from None
    wa = client.Client(
        PinnedTransport(ip, inner=_inner),
        phone_number_id=phone_number_id,
        waba_id=waba_id,
        access_token=token,
    )
    try:
        number = await wa.phone_number()
    except client.WhatsAppError as exc:
        raise _failure(exc.code) from None
    finally:
        await wa.aclose()
    return _label(number)
