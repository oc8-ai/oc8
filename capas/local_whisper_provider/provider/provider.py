"""Contribute the `local_whisper` model provider: the platform's Whisper server.

The URL is the platform's (`settings.speech_local_url`), never a tenant's: a
stored base URL or key is ignored, so a model config cannot point the keyless
provider anywhere else. The server is speaches, so transcriptions ask for its
voice-activity filter.
"""

from __future__ import annotations

from typing import Any

from oc8.modelrouter.adapters.openai_compatible import OpenAICompatibleAdapter


def register(contrib: Any) -> None:
    contrib.add_model_provider(
        canonical="local_whisper",
        locality="local",
        # speaches takes `vad_filter`: silence and noise are cut before
        # decoding, so they are not "heard" as words.
        factory=lambda settings, _base_url, _api_key: OpenAICompatibleAdapter(
            settings.speech_local_url or "", transcription_fields={"vad_filter": "true"}
        ),
        available=lambda settings, _key: bool(settings.speech_local_url),
        platform_hosted=True,
    )
