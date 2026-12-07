"""Verify a signed bearer token (a JWT) against a published key set (JWKS).

A sender that signs its calls with an asymmetric key publishes the public
half at a JWKS URL, either directly or through an OpenID metadata document
whose `jwks_uri` names it. `SignedBearerVerifier` holds what a caller trusts
about one such sender (where its keys live, which issuers and algorithms are
acceptable, how much clock skew to allow) and checks a token against it,
with the audience given per call because one sender usually signs for many
recipients.

The key cache, its refresh budget and its fetch backoff are kept per key
URL and shared by every verifier in the process that names the same URL: two
callers trusting one signer share one cache and one budget. A token whose
`kid` is not in the cache forces one refetch, because keys rotate, but the
header naming the `kid` is unverified: anyone can make one up. So a forced
refetch happens at most once every `FORCED_REFRESH_MIN_INTERVAL_SECONDS` per
URL, and after a failed fetch no new fetch is tried within that interval
either. A forged token with random key ids therefore cannot drive more than
one outbound request per interval.

The backoff limits fetches only, never verification with fresh keys.
Once cached keys are past their lifetime and a refetch fails, a verifier
fails closed by default (`stale_grace_s=0`). A verifier given a
`stale_grace_s` keeps using the cached keys for that long past their
lifetime, but only after a transport failure (connect error, timeout, 5xx):
never after a 4xx, a redirect, a refused address, or a document that is not
JSON or not a key set, because those may mean the signer withdrew its keys
or someone else answered. While stale keys are served an error is logged at
most once a minute per URL and the `oc8.signed_bearer.stale_keys` counter is
incremented. The grace is the caller's, the cache is shared: two verifiers
of one URL with different graces each apply their own. A request with fresh
keys, or with stale keys it may use, never waits on another request's fetch.

RSA keys shorter than 2048 bits are refused.

Fetches go through the outbound guard (`guard_outbound_url` plus
`PinnedTransport`), over https only, without redirects, under a timeout and a
size cap.

Everything fails closed: any problem (malformed token, unknown key, a key or
algorithm outside the allowed set, wrong issuer or audience, expired, an
unreachable or unusable key endpoint) raises `SignedBearerRejected`. The
reason is in the message for logs; callers should not echo it to the sender.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import httpx
import jwt

from oc8.net.outbound import USER_AGENT, PinnedTransport, guard_outbound_url
from oc8.observability import record_stale_signing_keys

logger = logging.getLogger(__name__)

#: How long a fetched key set is used before a routine refetch.
KEYS_CACHE_TTL_SECONDS = 3600.0
#: The floor between two forced refetches of one URL (on an unknown `kid`),
#: and between a failed fetch and the next attempt.
FORCED_REFRESH_MIN_INTERVAL_SECONDS = 30.0
#: The floor between two error logs about serving stale keys, per URL.
STALE_LOG_INTERVAL_SECONDS = 60.0
#: Default timeout for one key-set fetch, DNS and connect included.
FETCH_TIMEOUT_SECONDS = 10.0
#: A key set or metadata document larger than this is refused.
MAX_DOCUMENT_BYTES = 512 * 1024

#: Only asymmetric algorithms. A symmetric one (HS*) would let a caller sign
#: with the PUBLIC key as the HMAC secret, and `none` signs nothing.
_ASYMMETRIC_ALGORITHMS = frozenset(
    {"RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512", "EdDSA"}
)


class SignedBearerRejected(Exception):
    """The token did not verify. The message says why, for logs only."""


@dataclass
class _KeySet:
    keys: dict[str, dict[str, Any]] = field(default_factory=dict)
    fetched_at: float | None = None
    forced_at: float | None = None
    failed_at: float | None = None
    #: Held across a fetch so concurrent misses collapse into one request.
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    #: Whether the last failed fetch was a transport failure (the only kind
    #: after which stale keys may be served).
    failed_transient: bool = False
    stale_logged_at: float | None = None

    def fresh(self, now: float, ttl: float) -> bool:
        return self.fetched_at is not None and now - self.fetched_at < ttl

    def stale_allowed(self, now: float, ttl: float, grace: float) -> bool:
        """Past their lifetime, but inside the caller's grace, after a
        transport failure."""
        return (
            grace > 0
            and self.fetched_at is not None
            and self.failed_at is not None
            and self.failed_transient
            and now - self.fetched_at < ttl + grace
        )


_key_sets: dict[str, _KeySet] = {}


def clear_key_cache() -> None:
    """Forget every cached key set and refresh budget (tests use this)."""
    _key_sets.clear()


async def _fetch_json(url: str, *, timeout_s: float) -> Any:
    """GET `url` as JSON through the outbound guard: https only, the checked
    address pinned, no redirects, at most `MAX_DOCUMENT_BYTES`."""
    if urlsplit(url).scheme != "https":
        raise SignedBearerRejected("key endpoint is not https")
    ip = await asyncio.to_thread(guard_outbound_url, url)
    async with (
        httpx.AsyncClient(
            transport=PinnedTransport(ip),
            timeout=timeout_s,
            follow_redirects=False,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        ) as client,
        client.stream("GET", url) as response,
    ):
        response.raise_for_status()
        body = bytearray()
        async for chunk in response.aiter_bytes():
            body.extend(chunk)
            if len(body) > MAX_DOCUMENT_BYTES:
                raise SignedBearerRejected("key endpoint answered with too large a document")
    return json.loads(bytes(body))


def _index_keys(document: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(document, dict) or not isinstance(document.get("keys"), list):
        raise SignedBearerRejected("key endpoint answered with something that is not a JWKS")
    keys: dict[str, dict[str, Any]] = {}
    for entry in document["keys"]:
        if not isinstance(entry, dict):
            continue
        kid = entry.get("kid")
        if not isinstance(kid, str) or not kid:
            continue
        if entry.get("use") not in (None, "sig"):
            continue
        keys[kid] = entry
    return keys


async def _load_keys(
    source: str, *, via_metadata: bool, timeout_s: float
) -> dict[str, dict[str, Any]]:
    async def load() -> dict[str, dict[str, Any]]:
        jwks_url: Any = source
        if via_metadata:
            metadata = await _fetch_json(source, timeout_s=timeout_s)
            jwks_url = metadata.get("jwks_uri") if isinstance(metadata, dict) else None
            if not isinstance(jwks_url, str) or not jwks_url:
                raise SignedBearerRejected("metadata document names no jwks_uri")
        return _index_keys(await _fetch_json(jwks_url, timeout_s=timeout_s))

    return await asyncio.wait_for(load(), timeout_s)


def _is_transient(exc: BaseException) -> bool:
    """A failure of the transport, not of what the endpoint said."""
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code >= 500
    return isinstance(exc, httpx.TransportError | TimeoutError)


async def _keys(
    source: str, *, via_metadata: bool, force: bool, ttl: float, grace: float, timeout_s: float
) -> dict[str, dict[str, Any]]:
    key_set = _key_sets.setdefault(source, _KeySet())
    now = time.monotonic()
    # Without the lock: a request the cache can answer never waits on a fetch
    # another request has in flight.
    if not force:
        if key_set.fresh(now, ttl):
            return key_set.keys
        if key_set.lock.locked() and key_set.stale_allowed(now, ttl, grace):
            return _stale(key_set, source, now)
    async with key_set.lock:
        now = time.monotonic()
        if not force and key_set.fresh(now, ttl):
            return key_set.keys
        if (
            force
            and key_set.forced_at is not None
            and now - key_set.forced_at < FORCED_REFRESH_MIN_INTERVAL_SECONDS
        ):
            # Whatever is cached. A made-up kid is still missing from it,
            # and the caller's answer to that is to refuse.
            return _held(key_set, source, now, ttl, grace)
        if (
            key_set.failed_at is not None
            and now - key_set.failed_at < FORCED_REFRESH_MIN_INTERVAL_SECONDS
        ):
            # No new fetch yet; held keys still verify if they may.
            return _held(key_set, source, now, ttl, grace)
        if force:
            key_set.forced_at = now
        try:
            keys = await _load_keys(source, via_metadata=via_metadata, timeout_s=timeout_s)
        except Exception as exc:
            key_set.failed_at = now
            key_set.failed_transient = _is_transient(exc)
            logger.warning("could not read the signing keys at %s (%s)", source, type(exc).__name__)
            if key_set.fresh(now, ttl) or key_set.stale_allowed(now, ttl, grace):
                return _held(key_set, source, now, ttl, grace)
            if isinstance(exc, SignedBearerRejected):
                raise
            raise SignedBearerRejected("could not read the signing keys") from exc
        key_set.keys = keys
        key_set.fetched_at = now
        key_set.failed_at = None
        key_set.failed_transient = False
        return keys


def _held(
    key_set: _KeySet, source: str, now: float, ttl: float, grace: float
) -> dict[str, dict[str, Any]]:
    """The cached keys while they may be used, else a refusal."""
    if key_set.fresh(now, ttl):
        return key_set.keys
    if key_set.stale_allowed(now, ttl, grace):
        return _stale(key_set, source, now)
    raise SignedBearerRejected("no usable signing keys; key endpoint failed")


def _stale(key_set: _KeySet, source: str, now: float) -> dict[str, dict[str, Any]]:
    if key_set.stale_logged_at is None or now - key_set.stale_logged_at >= (
        STALE_LOG_INTERVAL_SECONDS
    ):
        key_set.stale_logged_at = now
        logger.error(
            "serving stale signing keys for %s: refreshing them fails (last fetch %.0f s ago)",
            source,
            now - (key_set.fetched_at or now),
        )
    record_stale_signing_keys(host=urlsplit(source).hostname or "")
    return key_set.keys


def unverified_claims(token: str) -> dict[str, Any] | None:
    """The token's claims WITHOUT any verification, or None if it is not a
    JWT. Only for routing a call to the credential that will then verify it;
    never for a decision."""
    try:
        claims = jwt.decode(token, options={"verify_signature": False})
    except jwt.PyJWTError:
        return None
    return claims if isinstance(claims, dict) else None


def bearer_token(headers: Mapping[str, str]) -> str | None:
    """The token of an `Authorization: Bearer <token>` header, or None."""
    auth = ""
    for name, value in headers.items():
        if name.lower() == "authorization":
            auth = value
            break
    scheme, _, token = auth.strip().partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    return token.strip()


@dataclass(frozen=True)
class SignedBearerVerifier:
    """What a caller trusts about one signer. Give exactly one of `jwks_url`
    and `metadata_url` (an OpenID metadata document with a `jwks_uri`)."""

    issuers: Sequence[str]
    jwks_url: str | None = None
    metadata_url: str | None = None
    algorithms: Sequence[str] = ("RS256",)
    #: Seconds of clock skew allowed on `exp`, `nbf` and `iat`.
    leeway: float = 0.0
    fetch_timeout_s: float = FETCH_TIMEOUT_SECONDS
    cache_ttl: float = KEYS_CACHE_TTL_SECONDS
    #: Seconds past `cache_ttl` that cached keys stay usable while
    #: refetching them fails at the transport. 0 fails closed.
    stale_grace_s: float = 0.0

    def __post_init__(self) -> None:
        # A str is a Sequence[str] too: "https://x" would become one issuer
        # per character, and PyJWT would accept any of them.
        if isinstance(self.issuers, str):
            raise ValueError("issuers must be a list of issuers, not a single string")
        if isinstance(self.algorithms, str):
            raise ValueError("algorithms must be a list of algorithms, not a single string")
        object.__setattr__(self, "issuers", tuple(self.issuers))
        object.__setattr__(self, "algorithms", tuple(self.algorithms))
        if (self.jwks_url is None) == (self.metadata_url is None):
            raise ValueError("give exactly one of jwks_url and metadata_url")
        if not self.issuers or any(not i for i in self.issuers):
            raise ValueError("at least one non-empty issuer is required")
        if self.stale_grace_s < 0:
            raise ValueError("stale_grace_s must not be negative")
        if not self.algorithms:
            raise ValueError("at least one algorithm is required")
        refused = set(self.algorithms) - _ASYMMETRIC_ALGORITHMS
        if refused:
            raise ValueError(f"only asymmetric algorithms are allowed, not {sorted(refused)}")

    async def verify(self, token: str, *, audience: str | Sequence[str]) -> dict[str, Any]:
        """The verified claims, or `SignedBearerRejected`."""
        if not audience or (not isinstance(audience, str) and not all(audience)):
            raise SignedBearerRejected("no expected audience")
        try:
            return await self._verify(token, audience)
        except SignedBearerRejected:
            raise
        except Exception as exc:
            raise SignedBearerRejected(f"token did not verify ({type(exc).__name__})") from exc

    async def _verify(self, token: str, audience: str | Sequence[str]) -> dict[str, Any]:
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as exc:
            raise SignedBearerRejected("not a JWT") from exc
        alg = header.get("alg")
        if not isinstance(alg, str) or alg not in self.algorithms:
            raise SignedBearerRejected("algorithm not allowed")
        kid = header.get("kid")
        if not isinstance(kid, str) or not kid:
            raise SignedBearerRejected("token names no key id")
        source = self.jwks_url or self.metadata_url
        assert source is not None
        via_metadata = self.jwks_url is None
        key_data = (await self._keys(source, via_metadata, force=False)).get(kid)
        if key_data is None:
            # The signer may have rotated its keys since the cache was built.
            key_data = (await self._keys(source, via_metadata, force=True)).get(kid)
        if key_data is None:
            raise SignedBearerRejected("unknown key id")
        if key_data.get("alg") not in (None, alg):
            raise SignedBearerRejected("key is published for another algorithm")
        try:
            key = jwt.PyJWK(key_data, algorithm=alg)
            claims: dict[str, Any] = jwt.decode(
                token,
                key=key,
                algorithms=[alg],
                audience=audience,
                issuer=list(self.issuers),
                leeway=self.leeway,
                options={
                    "require": ["exp", "iss", "aud"],
                    "enforce_minimum_key_length": True,
                },
            )
        except jwt.PyJWTError as exc:
            raise SignedBearerRejected(f"token did not verify ({type(exc).__name__})") from exc
        return claims

    async def _keys(
        self, source: str, via_metadata: bool, *, force: bool
    ) -> dict[str, dict[str, Any]]:
        return await _keys(
            source,
            via_metadata=via_metadata,
            force=force,
            ttl=self.cache_ttl,
            grace=self.stale_grace_s,
            timeout_s=self.fetch_timeout_s,
        )
