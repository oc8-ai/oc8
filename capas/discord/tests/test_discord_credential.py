"""The connection test for a Discord bot login: it asks Discord who the
token belongs to, posts nothing, and words a failure without the token."""

from __future__ import annotations

from types import ModuleType

import httpx
import pytest

from oc8.credentials.errors import CredentialCheckFailed

from .conftest import TOKEN, FakeDiscord

pytestmark = pytest.mark.asyncio


async def test_a_good_token_passes_with_one_read_and_no_post(
    discord_credential: ModuleType, discord: FakeDiscord, discord_core_api: ModuleType
) -> None:
    await discord_credential.validate_discord_bot({"token": TOKEN})

    assert [f"{r.method} {r.url.path}" for r in discord.requests] == ["GET /api/v10/users/@me"]
    bot = await discord_core_api.check_login(discord_core_api.Client.from_fields({"token": TOKEN}))
    assert (bot.id, bot.name) == ("900000000000000001", "Helper")


async def test_a_wrong_token_is_reported_as_auth_without_the_token(
    discord_credential: ModuleType, discord: FakeDiscord
) -> None:
    with pytest.raises(CredentialCheckFailed) as failed:
        await discord_credential.validate_discord_bot({"token": "wrong-token-value"})

    assert failed.value.reason == "auth"
    assert failed.value.detail is not None and "refused the bot token" in failed.value.detail
    assert "wrong-token-value" not in failed.value.detail


async def test_an_empty_token_is_refused_before_any_call(
    discord_credential: ModuleType, discord: FakeDiscord
) -> None:
    with pytest.raises(CredentialCheckFailed, match="No bot token"):
        await discord_credential.validate_discord_bot({"token": "  "})
    assert discord.requests == []


async def test_discord_being_down_is_unreachable_not_a_bad_token(
    discord_credential: ModuleType,
    discord: FakeDiscord,
    discord_core_api: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def down(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route")

    monkeypatch.setattr(discord_core_api, "transport", httpx.MockTransport(down))

    with pytest.raises(CredentialCheckFailed) as failed:
        await discord_credential.validate_discord_bot({"token": TOKEN})
    assert failed.value.reason == "unreachable"
