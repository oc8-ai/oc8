"""The `local_whisper` provider: the platform's own Whisper server, offered to
every tenant without a key, and only while `OC8_SPEECH_LOCAL_URL` names it.

Loaded through the REAL loader, so the `plugin.toml` entry-point string is
proved too (see opaas_ai_provider's test for why that matters).
"""

from __future__ import annotations

import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from oc8.capas import contributions, loader
from oc8.capas.discovery import find_plugin
from oc8.config import get_settings
from oc8.modelrouter.registry import ProviderEntry

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
PLUGINS_ROOT = PLUGIN_ROOT.parent


def _evict() -> None:
    """`provider` is every model adapter's package name, and sys.modules is
    keyed by name: drop any cached copy on both sides of a test."""
    for stale in [n for n in sys.modules if n == "provider" or n.startswith("provider.")]:
        del sys.modules[stale]


@pytest.fixture(autouse=True)
def _plugin_path(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("OC8_CAPAS_PATH", str(PLUGINS_ROOT))
    monkeypatch.delenv("OC8_SPEECH_LOCAL_URL", raising=False)
    get_settings.cache_clear()
    loader.reset_for_tests()
    contributions.reset_for_tests()
    _evict()
    yield
    _evict()
    loader.reset_for_tests()
    contributions.reset_for_tests()
    get_settings.cache_clear()


def _entry() -> ProviderEntry:
    found = find_plugin("local_whisper_provider")
    assert found is not None, "local_whisper_provider was not discovered at all"
    assert found.valid, found.error
    assert found.manifest is not None
    assert found.trust == "first_party"
    assert found.manifest["entry_points"]["providers"] == "provider.provider:register"
    assert loader.load_plugin(found) is True
    return contributions.providers_for("local_whisper_provider")["local_whisper"]


def test_the_provider_is_local_keyless_and_platform_hosted() -> None:
    entry = _entry()
    assert entry.locality == "local"
    assert entry.platform_hosted is True


def test_it_is_available_only_while_the_local_url_is_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entry = _entry()
    assert entry.available(get_settings(), None) is False

    monkeypatch.setenv("OC8_SPEECH_LOCAL_URL", "http://whisper:8000/v1")
    get_settings.cache_clear()
    assert entry.available(get_settings(), None) is True


def test_the_adapter_always_calls_the_platform_url_without_a_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OC8_SPEECH_LOCAL_URL", "http://whisper:8000/v1/")
    get_settings.cache_clear()
    entry = _entry()
    # A stored base URL or key never redirects it: the server is the platform's.
    adapter = entry.factory(get_settings(), "https://elsewhere.example/v1", "sk-stray")
    assert adapter.base_url == "http://whisper:8000/v1"  # type: ignore[attr-defined]
    assert adapter.api_key == ""  # type: ignore[attr-defined]
    assert callable(getattr(adapter, "transcribe", None))
    # Only the platform's Whisper (speaches) is asked for its VAD filter.
    assert adapter._transcription_fields == {"vad_filter": "true"}  # type: ignore[attr-defined]
