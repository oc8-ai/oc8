"""The connection test for a `mail_account` login: log in to the incoming
server (IMAP or POP3) and to SMTP, or open the JMAP session and check it can
send as the sender address; send nothing. When the login names a CalDAV or
CardDAV server, sign in there too and find a calendar or address book.

Runs in the core process, under core's outbound rule for addresses a person
typed (`events.source.guard` does the same for the poller). The protocol work
is in `mcp_bridge` (`mailbox.py`, `jmap.py`, `dav.py`), loaded by path with
its package, for the reason `events/source.py` gives.
"""

from __future__ import annotations

import asyncio
import importlib
import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

from oc8.credentials.errors import CredentialCheckFailed
from oc8.net.outbound import OutboundBlocked, guard_outbound_host, resolve_ips

_PACKAGE = "oc8_capa_email_bridge"


# Keep in sync with the copy in events/source.py.
def load_bridge_module(name: str) -> ModuleType:
    """A module of the `mcp_bridge` package, which is loaded once by path
    under a name of its own, so its modules can import each other relatively
    and the generic name `mcp_bridge` is never cached in the core process."""
    if _PACKAGE not in sys.modules:
        package_dir = Path(__file__).resolve().parent / "mcp_bridge"
        spec = importlib.util.spec_from_file_location(
            _PACKAGE,
            package_dir / "__init__.py",
            submodule_search_locations=[str(package_dir)],
        )
        assert spec is not None and spec.loader is not None
        package = importlib.util.module_from_spec(spec)
        sys.modules[_PACKAGE] = package
        try:
            spec.loader.exec_module(package)
        except BaseException:
            sys.modules.pop(_PACKAGE, None)
            raise
    return importlib.import_module(f"{_PACKAGE}.{name}")


async def validate_mail_account(values: dict[str, str]) -> str | None:
    """Check the login; return a short label for it (JMAP) or None."""
    mailbox = load_bridge_module("mailbox")
    jmap = load_bridge_module("jmap")
    dav = load_bridge_module("dav")

    def guard(host: str) -> list[str]:
        # As `events.source.guard`: resolved once, and only what core
        # checked is connected to.
        checked: list[str] = []

        def resolve(name: str) -> list[str]:
            checked[:] = list(dict.fromkeys(resolve_ips(name)))
            return list(checked)

        try:
            guard_outbound_host(host, resolver=resolve)
        except OutboundBlocked:
            raise mailbox.MailError(
                f"The mail server {host} is not reachable from here.", reason="unreachable"
            ) from None
        return checked

    try:
        account = mailbox.Account.from_fields(values)
        if account.incoming_protocol == "jmap":
            label: str | None = await asyncio.to_thread(jmap.check, account, guard=guard)
        else:
            await asyncio.to_thread(mailbox.check_login, account, guard=guard)
            label = await asyncio.to_thread(_dav_label, dav, account, guard)
    except mailbox.MailError as exc:
        raise CredentialCheckFailed(str(exc), reason=exc.reason) from None
    return label


def _dav_label(dav: ModuleType, account: Any, guard: Any) -> str | None:
    """For an IMAP/POP3 login: check the CalDAV and CardDAV servers it names
    (`dav.check`) and label what was found, `IMAP at imap.example.com ·
    calendar (CalDAV)`; None when it names neither, as before they existed."""
    parts = [
        dav.check(account, kind, guard)
        for kind, url in (("calendar", account.caldav_url), ("addressbook", account.carddav_url))
        if url
    ]
    if not parts:
        return None
    where = f"{account.incoming_protocol.upper()} at {account.incoming_host}"
    return " · ".join([where, *parts])
