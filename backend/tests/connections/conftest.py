from __future__ import annotations

import base64
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from oc8 import config
from oc8.credentials.errors import CredentialCheckFailed

_PLUGINS_DIR = Path(__file__).resolve().parents[3] / "capas"


@pytest.fixture(autouse=True)
def _connection_settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("OC8_CAPAS_PATH", str(_PLUGINS_DIR))
    config.get_settings.cache_clear()
    s = config.get_settings()
    monkeypatch.setattr(s, "secret_kek", base64.b64encode(bytes(range(32))).decode(), raising=False)
    monkeypatch.setattr(s, "frontend_base_url", "https://app.example.com", raising=False)
    monkeypatch.setattr(s, "oauth_redirect_base_url", "https://api.example.com", raising=False)
    yield
    config.get_settings.cache_clear()


@pytest.fixture
def system_validator(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, str]]:
    """Replace the live login check of a type, whoever owns it: a wrong password
    is an auth error."""
    seen: list[dict[str, str]] = []

    async def validate(values: dict[str, str]) -> str:
        seen.append(values)
        if values.get("password") != "s3cret":
            raise CredentialCheckFailed("Access Denied: wrong login/password")
        return "Anna"

    async def load(db: Any, *, tenant_id: Any, credential_type: str, cred_type: Any) -> Any:
        return validate

    async def load_owner(owner: Any, cred_type: Any) -> Any:
        return validate

    monkeypatch.setattr("oc8.credentials.service._load_validator", load)
    monkeypatch.setattr("oc8.credentials.service._load_owner_validator", load_owner)
    monkeypatch.setattr("oc8.net.outbound.resolve_ips", lambda host: ["93.184.216.34"])
    return seen
