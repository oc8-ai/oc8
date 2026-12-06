"""The connection test for a `teams_agent_bot` login: mint a Bot Framework
token and a Microsoft Graph token with the app id, client secret and tenant,
and send nothing.

Runs in the core process. The API work is `mcp_bridge/api.py`, loaded by path
under a name of its own for the reason `events/source.py` gives. Microsoft's
sign-in host is fixed, so there is no address a person typed to check.
"""

from __future__ import annotations

import importlib.util
import sys
import uuid
from pathlib import Path
from types import ModuleType

from oc8.credentials.errors import CredentialCheckFailed

_MODULE = "oc8_capa_teams_api"


def _load_api() -> ModuleType:
    loaded = sys.modules.get(_MODULE)
    if loaded is not None:
        return loaded
    path = Path(__file__).resolve().parent / "mcp_bridge" / "api.py"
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


#: The login type of the teams_approvals capa: a bot of its own.
APPROVALS_BOT_TYPE = "teams_bot"


async def approvals_bot_with(tenant_id: uuid.UUID, app_id: str) -> bool:
    """Whether the organisation already keeps `app_id` as a Teams approvals
    bot (`teams_bot`). An Azure Bot has one messaging endpoint, so one bot
    cannot serve both capas: each needs its own."""
    from sqlalchemy import func, select

    from oc8 import models as m
    from oc8.db.session import tenant_session

    async with tenant_session(tenant_id) as db:
        found = await db.scalar(
            select(m.Credential.id)
            .where(
                m.Credential.credential_type == APPROVALS_BOT_TYPE,
                func.lower(m.Credential.field_values["app_id"].astext) == app_id.strip().lower(),
            )
            .limit(1)
        )
    return found is not None


# Two different "tenants" meet here: `values["tenant_id"]` is the bot's
# Microsoft Entra tenant (a field of the login, where tokens are minted),
# while the `tenant_id` keyword is the oc8 organisation the login belongs to
# (core passes it, `credentials.service._run_validate`), used only to look at
# the organisation's other logins.


async def validate_teams_bot(values: dict[str, str], *, tenant_id: uuid.UUID | None = None) -> str:
    """Passes when both tokens can be minted, and names the app: core shows
    that beside the passed check. Refused first when the organisation uses
    the same app id for Teams approvals."""
    api = _load_api()
    app_id = str(values.get("app_id") or "")
    if tenant_id is not None and app_id and await approvals_bot_with(tenant_id, app_id):
        raise CredentialCheckFailed(
            "This Azure Bot is already the bot of Teams approvals. A bot has one messaging "
            "endpoint, so give the Teams tools an Azure Bot of their own.",
            reason="invalid",
        )
    try:
        async with api.Client.from_fields(values) as client:
            checked: str = await api.check_login(client)
            return f"Bot {checked}"
    except api.TeamsError as exc:
        raise CredentialCheckFailed(str(exc), reason=exc.reason) from None
