"""Setup-time proof that a submitted app id and app password actually work
together (§13 setup_validate). Called once, when an admin submits the
credential form -- before either value is ever handed to `channel.build()`.
A wrong registration found here costs one rejected form; found in
production it costs an approval that silently never reaches anyone.
"""

from __future__ import annotations

import uuid

import httpx

from oc8.credentials.errors import CredentialCheckFailed

from .channel import mint_access_token

#: The login type of the teams capa (agents' Teams tools): a bot of its own.
TOOLS_BOT_TYPE = "teams_agent_bot"


async def tools_bot_with(tenant_id: uuid.UUID, app_id: str) -> bool:
    """Whether the organisation already keeps `app_id` as the bot of the
    Teams tools (`teams_agent_bot`). An Azure Bot has one messaging endpoint,
    so one bot cannot serve both capas."""
    from sqlalchemy import func, select

    from oc8 import models as m
    from oc8.db.session import tenant_session

    async with tenant_session(tenant_id) as db:
        found = await db.scalar(
            select(m.Credential.id)
            .where(
                m.Credential.credential_type == TOOLS_BOT_TYPE,
                func.lower(m.Credential.field_values["app_id"].astext) == app_id.strip().lower(),
            )
            .limit(1)
        )
    return found is not None


# `values["tenant_id"]` is the bot's Microsoft Entra tenant (a field of the
# login); the `tenant_id` keyword is the oc8 organisation the login belongs
# to, passed by core (`credentials.service._run_validate`).
async def validate(values: dict[str, str], *, tenant_id: uuid.UUID | None = None) -> None:
    # Fixed wording only: Microsoft's error text and transport errors are
    # not ours to show (they are logged by the credential service).
    app_id = values.get("app_id", "")
    app_password = values.get("app_password", "")
    if not app_id:
        raise CredentialCheckFailed("no app id submitted", reason="invalid")
    if not app_password:
        raise CredentialCheckFailed("no app password submitted", reason="invalid")
    if tenant_id is not None and await tools_bot_with(tenant_id, app_id):
        raise CredentialCheckFailed(
            "This Azure Bot is already the bot of the Teams tools. A bot has one messaging "
            "endpoint, so give approvals an Azure Bot of their own.",
            reason="invalid",
        )
    try:
        await mint_access_token(
            app_id=app_id, app_password=app_password, tenant=values.get("tenant_id", "")
        )
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        raise CredentialCheckFailed(
            f"Microsoft rejected this app registration (HTTP {status})",
            reason="auth" if status in (400, 401, 403) else "invalid",
        ) from exc
    except httpx.HTTPError as exc:
        raise CredentialCheckFailed("Could not reach Microsoft", reason="unreachable") from exc
