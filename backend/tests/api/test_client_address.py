"""`client_address`: the rate-limit bucket of a request. X-Forwarded-For is
believed only from a configured proxy, read from the right, and an IPv6
client is one /64."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from starlette.requests import Request

from oc8.api.deps import client_address
from oc8.config import get_settings


def _request(peer: str, forwarded: str | list[str] | None = None) -> Request:
    lines = [forwarded] if isinstance(forwarded, str) else (forwarded or [])
    headers = [(b"x-forwarded-for", line.encode()) for line in lines]
    return Request(
        {"type": "http", "method": "POST", "path": "/", "headers": headers, "client": (peer, 1)}
    )


@pytest.fixture
def proxies(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    settings = get_settings()
    monkeypatch.setattr(settings, "trusted_proxies", "10.0.0.0/8, fd00::/8")
    monkeypatch.setattr(settings, "trusted_proxy_hops", 1)
    yield


def test_by_default_the_header_is_not_believed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "trusted_proxies", "")
    assert client_address(_request("10.0.0.5", "198.51.100.7")) == "10.0.0.5"


def test_an_untrusted_peer_cannot_name_another_address(proxies: None) -> None:
    assert client_address(_request("203.0.113.9", "198.51.100.7")) == "203.0.113.9"


def test_a_trusted_proxy_names_the_client_it_appended(proxies: None) -> None:
    got = client_address(_request("10.0.0.5", "1.2.3.4, 198.51.100.7"))
    assert got == "198.51.100.7", "only the entry the proxy appended counts"


def test_further_hops_are_skipped(proxies: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "trusted_proxy_hops", 2)
    # client-written, real client, the load balancer's own address
    got = client_address(_request("10.0.0.5", "1.2.3.4, 198.51.100.7, 192.0.2.1"))
    assert got == "198.51.100.7"


def test_trusted_entries_are_skipped_from_the_right(proxies: None) -> None:
    got = client_address(_request("10.0.0.5", "198.51.100.7, 10.1.2.3"))
    assert got == "198.51.100.7"


def test_garbage_where_the_client_should_be_falls_back_to_the_peer(proxies: None) -> None:
    assert client_address(_request("10.0.0.5", "not-an-ip")) == "10.0.0.5"


def test_an_ipv6_client_is_one_slash_64(proxies: None) -> None:
    a = client_address(_request("10.0.0.5", "2001:db8:1:2::1"))
    b = client_address(_request("10.0.0.5", "2001:db8:1:2:ffff::9"))
    c = client_address(_request("2001:db8:9:9::1"))
    assert a == b == "2001:db8:1:2::/64"
    assert c == "2001:db8:9:9::/64"


def test_an_ipv4_mapped_peer_is_its_ipv4_address(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "trusted_proxies", "")
    assert client_address(_request("::ffff:198.51.100.7")) == "198.51.100.7"


def test_a_forwarded_request_without_trusted_proxies_warns_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from oc8.api import deps

    monkeypatch.setattr(get_settings(), "trusted_proxies", "")
    monkeypatch.setattr(deps, "_warned_untrusted_forwarding", False)
    with caplog.at_level("WARNING", logger="oc8.api.deps"):
        client_address(_request("10.0.0.5"))
        assert caplog.records == [], "no header, no proxy, no warning"
        client_address(_request("10.0.0.5", "198.51.100.7"))
        client_address(_request("10.0.0.5", "198.51.100.8"))
    warnings = [r for r in caplog.records if "trusted_proxies is empty" in r.getMessage()]
    assert len(warnings) == 1


def test_every_forwarded_line_is_read_in_order(proxies: None) -> None:
    """A proxy that appends its own header line instead of extending the
    client's: the last line's last entry is still the one it vouches for."""
    got = client_address(_request("10.0.0.5", ["1.2.3.4", "198.51.100.7"]))
    assert got == "198.51.100.7"
