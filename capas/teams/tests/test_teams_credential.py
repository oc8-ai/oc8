"""The connection test of a `teams_agent_bot` login: both tokens are minted
from the bot's own tenant, nothing is sent, and a refusal is worded without
the secret."""

from __future__ import annotations

import uuid
from types import ModuleType

import pytest

from oc8.credentials.errors import CredentialCheckFailed

from .conftest import APP_ID, FIELDS, SECRET, TENANT, FakeMicrosoft

pytestmark = pytest.mark.asyncio


async def test_a_working_login_mints_a_bot_and_a_graph_token(
    microsoft: FakeMicrosoft, teams_credential: ModuleType
) -> None:
    label = await teams_credential.validate_teams_bot(dict(FIELDS))
    assert label == f"Bot {APP_ID}"
    assert microsoft.scopes == [
        "https://api.botframework.com/.default",
        "https://graph.microsoft.com/.default",
    ]
    assert all(f"/{TENANT}/oauth2/v2.0/token" in s.url for s in microsoft.seen)
    assert microsoft.calls() == []


async def test_a_wrong_secret_is_an_auth_failure_without_the_secret(
    microsoft: FakeMicrosoft, teams_credential: ModuleType
) -> None:
    with pytest.raises(CredentialCheckFailed) as caught:
        await teams_credential.validate_teams_bot({**FIELDS, "app_password": "wrong"})
    assert caught.value.reason == "auth"
    assert SECRET not in str(caught.value) and "wrong" not in str(caught.value)


@pytest.mark.parametrize(
    "fields",
    [
        {**FIELDS, "app_id": "not-a-guid"},
        {**FIELDS, "tenant_id": ""},
        {**FIELDS, "app_password": ""},
    ],
)
async def test_an_incomplete_login_is_refused_before_any_call(
    microsoft: FakeMicrosoft, teams_credential: ModuleType, fields: dict[str, str]
) -> None:
    with pytest.raises(CredentialCheckFailed):
        await teams_credential.validate_teams_bot(fields)
    assert microsoft.seen == []


@pytest.mark.parametrize("tenant", ["contoso.onmicrosoft.com", "contoso.com", "not-a-guid"])
async def test_a_tenant_domain_is_refused_with_the_guid_asked_for(
    microsoft: FakeMicrosoft, teams_credential: ModuleType, tenant: str
) -> None:
    """Teams names the tenant by its GUID in every activity: a domain would
    mint tokens and then drop every message as another tenant's."""
    with pytest.raises(CredentialCheckFailed) as caught:
        await teams_credential.validate_teams_bot({**FIELDS, "tenant_id": tenant})
    assert caught.value.reason == "invalid"
    assert "GUID" in str(caught.value) and "onmicrosoft.com" in str(caught.value)
    assert microsoft.seen == []


async def test_a_bot_already_used_for_approvals_is_refused_before_any_call(
    microsoft: FakeMicrosoft, teams_credential: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One Azure Bot per capa: its messaging endpoint can serve only one."""
    asked: list[tuple[uuid.UUID, str]] = []

    async def approvals_bot_with(tenant_id: uuid.UUID, app_id: str) -> bool:
        asked.append((tenant_id, app_id))
        return True

    monkeypatch.setattr(teams_credential, "approvals_bot_with", approvals_bot_with)
    tenant = uuid.uuid4()
    with pytest.raises(CredentialCheckFailed) as caught:
        await teams_credential.validate_teams_bot(dict(FIELDS), tenant_id=tenant)
    assert "Teams approvals" in str(caught.value) and caught.value.reason == "invalid"
    assert asked == [(tenant, APP_ID)]
    assert microsoft.seen == []
