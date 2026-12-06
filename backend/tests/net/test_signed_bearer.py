from __future__ import annotations

import asyncio
import base64
import json
import time
from collections.abc import Iterator
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

from oc8.net import signed_bearer
from oc8.net.outbound import PinnedTransport
from oc8.net.signed_bearer import (
    SignedBearerRejected,
    SignedBearerVerifier,
    bearer_token,
    unverified_claims,
)

JWKS_URL = "https://keys.example.test/jwks"
METADATA_URL = "https://keys.example.test/.well-known/openid-configuration"
ISSUER = "https://issuer.example.test"
AUDIENCE = "app-1"


@pytest.fixture(autouse=True)
def _fresh_cache() -> Iterator[None]:
    signed_bearer.clear_key_cache()
    yield
    signed_bearer.clear_key_cache()


def _keypair() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


KEY = _keypair()


def _jwk(private_key: rsa.RSAPrivateKey, *, kid: str = "k1") -> dict[str, Any]:
    data: dict[str, Any] = json.loads(RSAAlgorithm.to_jwk(private_key.public_key()))
    data.update(kid=kid, use="sig")
    return data


def _token(
    private_key: rsa.RSAPrivateKey = KEY,
    *,
    kid: str = "k1",
    aud: str = AUDIENCE,
    iss: str = ISSUER,
    exp_delta: int = 3600,
    algorithm: str = "RS256",
) -> str:
    now = int(time.time())
    payload = {"aud": aud, "iss": iss, "iat": now, "exp": now + exp_delta, "sub": "x"}
    return jwt.encode(payload, private_key, algorithm=algorithm, headers={"kid": kid})


class _Fetcher:
    def __init__(self, documents: dict[str, Any]) -> None:
        self.documents = documents
        self.calls: list[str] = []

    async def __call__(self, url: str, *, timeout_s: float) -> Any:
        self.calls.append(url)
        return self.documents[url]


class _Clock:
    now = 1000.0

    def monotonic(self) -> float:
        return self.now


def _install(monkeypatch: pytest.MonkeyPatch, documents: dict[str, Any]) -> _Fetcher:
    fetcher = _Fetcher(documents)
    monkeypatch.setattr(signed_bearer, "_fetch_json", fetcher)
    return fetcher


def _verifier(**kwargs: Any) -> SignedBearerVerifier:
    kwargs.setdefault("jwks_url", JWKS_URL)
    return SignedBearerVerifier(issuers=[ISSUER], **kwargs)


async def test_a_valid_token_returns_its_claims(monkeypatch: pytest.MonkeyPatch) -> None:
    fetcher = _install(monkeypatch, {JWKS_URL: {"keys": [_jwk(KEY)]}})

    claims = await _verifier().verify(_token(), audience=AUDIENCE)

    assert claims["sub"] == "x"
    # A second token is checked against the cached keys.
    await _verifier().verify(_token(), audience=AUDIENCE)
    assert fetcher.calls == [JWKS_URL]


async def test_keys_found_through_openid_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    fetcher = _install(
        monkeypatch,
        {METADATA_URL: {"jwks_uri": JWKS_URL}, JWKS_URL: {"keys": [_jwk(KEY)]}},
    )

    verifier = SignedBearerVerifier(issuers=[ISSUER], metadata_url=METADATA_URL)
    assert (await verifier.verify(_token(), audience=AUDIENCE))["sub"] == "x"
    assert fetcher.calls == [METADATA_URL, JWKS_URL]


@pytest.mark.parametrize(
    "token_kwargs",
    [
        {"iss": "https://someone-else.example.test"},
        {"aud": "another-app"},
        {"exp_delta": -3600},
        {"algorithm": "RS512"},
    ],
    ids=["wrong-issuer", "wrong-audience", "expired", "wrong-algorithm"],
)
async def test_a_token_outside_the_policy_is_refused(
    monkeypatch: pytest.MonkeyPatch, token_kwargs: dict[str, Any]
) -> None:
    _install(monkeypatch, {JWKS_URL: {"keys": [_jwk(KEY)]}})

    with pytest.raises(SignedBearerRejected):
        await _verifier().verify(_token(**token_kwargs), audience=AUDIENCE)


async def test_a_signature_by_another_key_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, {JWKS_URL: {"keys": [_jwk(KEY)]}})

    with pytest.raises(SignedBearerRejected):
        await _verifier().verify(_token(_keypair()), audience=AUDIENCE)


async def test_leeway_accepts_a_token_just_past_its_expiry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(monkeypatch, {JWKS_URL: {"keys": [_jwk(KEY)]}})
    token = _token(exp_delta=-30)

    with pytest.raises(SignedBearerRejected):
        await _verifier().verify(token, audience=AUDIENCE)
    assert await _verifier(leeway=300).verify(token, audience=AUDIENCE)


async def test_alg_none_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    fetcher = _install(monkeypatch, {JWKS_URL: {"keys": [_jwk(KEY)]}})
    now = int(time.time())
    token = jwt.encode(
        {"aud": AUDIENCE, "iss": ISSUER, "exp": now + 3600},
        None,  # type: ignore[arg-type]
        algorithm="none",
        headers={"kid": "k1"},
    )

    with pytest.raises(SignedBearerRejected):
        await _verifier().verify(token, audience=AUDIENCE)
    assert fetcher.calls == []


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


async def test_hs256_signed_with_the_public_key_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The classic key-confusion attack: HMAC over the token with the
    published RSA public key as the secret."""
    import hashlib
    import hmac

    _install(monkeypatch, {JWKS_URL: {"keys": [_jwk(KEY)]}})
    public_pem = KEY.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    now = int(time.time())
    header = _b64(json.dumps({"alg": "HS256", "typ": "JWT", "kid": "k1"}).encode())
    payload = _b64(json.dumps({"aud": AUDIENCE, "iss": ISSUER, "exp": now + 3600}).encode())
    signature = hmac.new(public_pem, f"{header}.{payload}".encode(), hashlib.sha256).digest()
    token = f"{header}.{payload}.{_b64(signature)}"

    with pytest.raises(SignedBearerRejected):
        await _verifier().verify(token, audience=AUDIENCE)
    # Even a verifier that wrongly listed HS256 cannot be built.
    with pytest.raises(ValueError):
        _verifier(algorithms=["RS256", "HS256"])
    with pytest.raises(ValueError):
        _verifier(algorithms=["none"])


async def test_a_key_published_for_another_algorithm_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    jwk = _jwk(KEY)
    jwk["alg"] = "RS512"
    _install(monkeypatch, {JWKS_URL: {"keys": [jwk]}})

    with pytest.raises(SignedBearerRejected):
        await _verifier().verify(_token(), audience=AUDIENCE)


async def test_an_unknown_kid_refreshes_at_most_once_per_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fetcher = _install(monkeypatch, {JWKS_URL: {"keys": [_jwk(KEY)]}})
    clock = _Clock()
    monkeypatch.setattr(signed_bearer, "time", clock)
    forged = _token(kid="made-up")

    for _ in range(5):
        with pytest.raises(SignedBearerRejected):
            await _verifier().verify(forged, audience=AUDIENCE)
    assert len(fetcher.calls) == 2, "one routine fetch, one forced refresh, no more"

    clock.now += signed_bearer.FORCED_REFRESH_MIN_INTERVAL_SECONDS - 1
    with pytest.raises(SignedBearerRejected):
        await _verifier().verify(forged, audience=AUDIENCE)
    assert len(fetcher.calls) == 2

    # Past the interval a real rotation is picked up.
    clock.now += 2
    rotated = _keypair()
    fetcher.documents[JWKS_URL] = {"keys": [_jwk(KEY), _jwk(rotated, kid="k2")]}
    assert await _verifier().verify(_token(rotated, kid="k2"), audience=AUDIENCE)
    assert len(fetcher.calls) == 3


async def test_the_refresh_budget_is_per_url(monkeypatch: pytest.MonkeyPatch) -> None:
    other = "https://other.example.test/jwks"
    fetcher = _install(monkeypatch, {JWKS_URL: {"keys": []}, other: {"keys": []}})

    for url in (JWKS_URL, other):
        with pytest.raises(SignedBearerRejected):
            await _verifier(jwks_url=url).verify(_token(kid="x"), audience=AUDIENCE)
    assert fetcher.calls == [JWKS_URL, JWKS_URL, other, other]


async def test_a_jwks_fetch_that_hangs_times_out_and_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def hang(url: str, *, timeout_s: float) -> Any:
        await asyncio.sleep(3600)

    monkeypatch.setattr(signed_bearer, "_fetch_json", hang)

    with pytest.raises(SignedBearerRejected):
        await asyncio.wait_for(
            _verifier(fetch_timeout_s=0.05).verify(_token(), audience=AUDIENCE), 5
        )


async def test_a_failed_fetch_is_not_retried_within_the_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    async def failing(url: str, *, timeout_s: float) -> Any:
        nonlocal calls
        calls += 1
        raise httpx.ConnectError("down")

    monkeypatch.setattr(signed_bearer, "_fetch_json", failing)
    for _ in range(3):
        with pytest.raises(SignedBearerRejected):
            await _verifier().verify(_token(), audience=AUDIENCE)
    assert calls == 1


@pytest.mark.parametrize("document", [[], {"keys": "nope"}, "text"])
async def test_a_key_set_of_the_wrong_shape_fails_closed(
    monkeypatch: pytest.MonkeyPatch, document: Any
) -> None:
    _install(monkeypatch, {JWKS_URL: document})

    with pytest.raises(SignedBearerRejected):
        await _verifier().verify(_token(), audience=AUDIENCE)


@pytest.mark.parametrize("token", ["", "not-a-jwt", "a.b.c"])
async def test_a_malformed_token_fails_closed(monkeypatch: pytest.MonkeyPatch, token: str) -> None:
    _install(monkeypatch, {JWKS_URL: {"keys": [_jwk(KEY)]}})

    with pytest.raises(SignedBearerRejected):
        await _verifier().verify(token, audience=AUDIENCE)


async def test_an_empty_audience_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, {JWKS_URL: {"keys": [_jwk(KEY)]}})

    with pytest.raises(SignedBearerRejected):
        await _verifier().verify(_token(aud=""), audience="")


async def test_the_fetch_refuses_plain_http_and_private_addresses() -> None:
    with pytest.raises(SignedBearerRejected):
        await signed_bearer._fetch_json("http://keys.example.test/jwks", timeout_s=1)
    with pytest.raises(ValueError):  # OutboundBlocked
        await signed_bearer._fetch_json("https://127.0.0.1/jwks", timeout_s=1)


def _stub_transport(
    monkeypatch: pytest.MonkeyPatch, handler: Any, seen: list[httpx.Request]
) -> None:
    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        response: httpx.Response = handler(request)
        return response

    def pinned(ip: str) -> PinnedTransport:
        return PinnedTransport(ip, inner=httpx.MockTransport(record))

    monkeypatch.setattr(signed_bearer, "guard_outbound_url", lambda url: "93.184.216.34")
    monkeypatch.setattr(signed_bearer, "PinnedTransport", pinned)


async def test_the_fetch_goes_to_the_checked_address(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[httpx.Request] = []
    _stub_transport(monkeypatch, lambda request: httpx.Response(200, json={"keys": []}), seen)

    assert await signed_bearer._fetch_json(JWKS_URL, timeout_s=1) == {"keys": []}
    assert seen[0].url.host == "93.184.216.34"
    assert seen[0].headers["Host"] == "keys.example.test"


async def test_the_fetch_refuses_an_oversized_document(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[httpx.Request] = []
    big = b"x" * (signed_bearer.MAX_DOCUMENT_BYTES + 1)
    _stub_transport(monkeypatch, lambda request: httpx.Response(200, content=big), seen)

    with pytest.raises(SignedBearerRejected):
        await signed_bearer._fetch_json(JWKS_URL, timeout_s=1)


async def test_the_fetch_does_not_follow_redirects(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[httpx.Request] = []
    _stub_transport(
        monkeypatch,
        lambda request: httpx.Response(302, headers={"Location": "https://127.0.0.1/"}),
        seen,
    )

    with pytest.raises(httpx.HTTPStatusError):
        await signed_bearer._fetch_json(JWKS_URL, timeout_s=1)
    assert len(seen) == 1


def test_unverified_claims_and_bearer_token() -> None:
    assert unverified_claims(_token())["aud"] == AUDIENCE  # type: ignore[index]
    assert unverified_claims("garbage") is None
    assert bearer_token({"authorization": "Bearer abc"}) == "abc"
    assert bearer_token({"Authorization": "bearer  abc "}) == "abc"
    assert bearer_token({"Authorization": "Basic abc"}) is None
    assert bearer_token({"Authorization": "Bearer "}) is None
    assert bearer_token({}) is None


def test_a_verifier_needs_one_key_source_and_an_issuer() -> None:
    with pytest.raises(ValueError):
        SignedBearerVerifier(issuers=[ISSUER])
    with pytest.raises(ValueError):
        SignedBearerVerifier(issuers=[ISSUER], jwks_url=JWKS_URL, metadata_url=METADATA_URL)
    with pytest.raises(ValueError):
        SignedBearerVerifier(issuers=[], jwks_url=JWKS_URL)


def test_issuers_given_as_one_string_are_refused() -> None:
    with pytest.raises(ValueError):
        SignedBearerVerifier(issuers=ISSUER, jwks_url=JWKS_URL)
    with pytest.raises(ValueError):
        SignedBearerVerifier(issuers=[ISSUER], jwks_url=JWKS_URL, algorithms="RS256")
    verifier = SignedBearerVerifier(issuers=[ISSUER], jwks_url=JWKS_URL, algorithms=["RS256"])
    assert verifier.issuers == (ISSUER,)
    assert verifier.algorithms == ("RS256",)


async def test_an_rsa_key_under_2048_bits_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    weak = rsa.generate_private_key(public_exponent=65537, key_size=1024)
    _install(monkeypatch, {JWKS_URL: {"keys": [_jwk(weak)]}})
    with pytest.warns(jwt.warnings.InsecureKeyLengthWarning):
        token = _token(weak)

    with pytest.raises(SignedBearerRejected, match="InvalidKeyError"):
        await _verifier().verify(token, audience=AUDIENCE)


async def test_stale_keys_are_served_while_a_routine_refetch_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    documents: dict[str, Any] = {JWKS_URL: {"keys": [_jwk(KEY)]}}
    calls = 0
    down = False

    async def fetch(url: str, *, timeout_s: float) -> Any:
        nonlocal calls
        calls += 1
        if down:
            raise httpx.ConnectError("down")
        return documents[url]

    clock = _Clock()
    monkeypatch.setattr(signed_bearer, "_fetch_json", fetch)
    monkeypatch.setattr(signed_bearer, "time", clock)
    verifier = _verifier()

    assert await verifier.verify(_token(), audience=AUDIENCE)
    assert calls == 1

    # Past the cache lifetime the endpoint is down: the cached keys still verify.
    down = True
    clock.now += signed_bearer.KEYS_CACHE_TTL_SECONDS + 1
    assert await verifier.verify(_token(), audience=AUDIENCE)
    assert calls == 2
    # Within the backoff no new fetch is tried, but verification still works.
    for _ in range(3):
        assert await verifier.verify(_token(), audience=AUDIENCE)
    assert calls == 2
    # An unknown kid during the backoff is refused without a fetch.
    with pytest.raises(SignedBearerRejected):
        await verifier.verify(_token(kid="made-up"), audience=AUDIENCE)
    assert calls == 2

    # After the backoff one new attempt; it fails, the keys still verify.
    clock.now += signed_bearer.FORCED_REFRESH_MIN_INTERVAL_SECONDS + 1
    assert await verifier.verify(_token(), audience=AUDIENCE)
    assert calls == 3

    # Past the grace period the stale keys are no longer trusted.
    clock.now += signed_bearer.STALE_KEYS_GRACE_SECONDS
    with pytest.raises(SignedBearerRejected):
        await verifier.verify(_token(), audience=AUDIENCE)
    clock.now += 1
    with pytest.raises(SignedBearerRejected):
        await verifier.verify(_token(), audience=AUDIENCE)

    # The endpoint recovers: keys are fetched again and verify.
    down = False
    clock.now += signed_bearer.FORCED_REFRESH_MIN_INTERVAL_SECONDS + 1
    assert await verifier.verify(_token(), audience=AUDIENCE)


async def test_cached_keys_never_wait_on_an_in_flight_fetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(monkeypatch, {JWKS_URL: {"keys": [_jwk(KEY)]}})
    clock = _Clock()
    monkeypatch.setattr(signed_bearer, "time", clock)
    verifier = _verifier()
    assert await verifier.verify(_token(), audience=AUDIENCE)

    key_set = signed_bearer._key_sets[JWKS_URL]
    async with key_set.lock:  # another request's fetch is in flight
        # Fresh keys: answered without the lock.
        assert await asyncio.wait_for(verifier.verify(_token(), audience=AUDIENCE), 1)
        # Stale keys within the grace period: answered without the lock too.
        clock.now += signed_bearer.KEYS_CACHE_TTL_SECONDS + 1
        assert await asyncio.wait_for(verifier.verify(_token(), audience=AUDIENCE), 1)
