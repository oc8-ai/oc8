"""The Redis record of a background job that must run at most once: a hash
written before the job's stream entry, claimed with HSETNX before any work,
and flagged (`done`, `told`) once. Shared by the channel voice job
(`oc8.channels.voice_job`) and the chat's audio files
(`oc8.chat.audio_files`); each names its own keys."""

from __future__ import annotations

from typing import Final

import redis.asyncio as redis

from oc8.config import get_settings

_REDIS_TIMEOUT_S: Final = 5.0


def redis_client() -> redis.Redis:
    return redis.from_url(
        get_settings().redis_url,
        decode_responses=True,
        socket_timeout=_REDIS_TIMEOUT_S,
        socket_connect_timeout=_REDIS_TIMEOUT_S,
    )


async def claim(key: str, *, required: str = "tenant_id") -> dict[str, str] | None:
    """The job's record, if this caller is the first to claim it. None when
    another caller claimed it, or when the record has expired (`required` is
    a field every live record holds)."""
    client = redis_client()
    try:
        claimed = await client.hsetnx(key, "claimed", "1")
        record = {str(k): str(v) for k, v in (await client.hgetall(key)).items()}
        if required not in record:
            # Expired: the claim just made a record of its own; drop it.
            await client.delete(key)
            return None
        return record if claimed else None
    finally:
        await client.aclose()


async def mark(key: str, field: str) -> bool:
    """Set a flag on the job's record once; True if this call set it."""
    client = redis_client()
    try:
        return bool(await client.hsetnx(key, field, "1"))
    finally:
        await client.aclose()


async def read(key: str) -> dict[str, str]:
    client = redis_client()
    try:
        return {str(k): str(v) for k, v in (await client.hgetall(key)).items()}
    finally:
        await client.aclose()
