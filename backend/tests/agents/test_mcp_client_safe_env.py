"""`_safe_env` is the one choke point every MCP subprocess launch goes
through (McpSession.__init__, agent/mcp_client.py) -- these tests cover the
oc8-branded User-Agent it now injects (see that module's own comment: a WAF
in front of a customer's system, e.g. Cloudflare, needs a real name to
allowlist instead of Python's bare `Python-urllib/<pyver>` default) without
spawning a real subprocess, since the dict it builds is pure, synchronous
logic."""

from __future__ import annotations

import os

import pytest

from oc8.agent.mcp_client import _SITECUSTOMIZE_DIR, _safe_env
from oc8.config import get_settings
from oc8.net.outbound import USER_AGENT


def test_sets_a_real_oc8_user_agent() -> None:
    env = _safe_env(None)
    assert env["OC8_USER_AGENT"] == USER_AGENT


def test_prepends_the_sitecustomize_dir_to_pythonpath() -> None:
    env = _safe_env(None)
    assert env["PYTHONPATH"] == _SITECUSTOMIZE_DIR


def test_a_plugins_own_pythonpath_survives_alongside_it() -> None:
    # microsoft365/google_workspace both ship their own tool_pack.toml
    # env.PYTHONPATH entry (their bridge package's own directory) -- the
    # sitecustomize dir must not clobber it, both need to stay importable.
    env = _safe_env({"PYTHONPATH": "/app/capas/microsoft365"})
    assert env["PYTHONPATH"] == os.pathsep.join([_SITECUSTOMIZE_DIR, "/app/capas/microsoft365"])


def test_sitecustomize_file_actually_exists_on_disk() -> None:
    # The whole mechanism is a no-op if this file is ever renamed/moved --
    # Python's `site` module only imports a module literally named
    # `sitecustomize`.
    from pathlib import Path

    assert (Path(_SITECUSTOMIZE_DIR) / "sitecustomize.py").is_file()


def test_the_operators_trust_store_reaches_the_tool_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Paths, not secrets: a private CA the operator trusts for core (its
    # connection checks, pollers) must be trusted by the tools too.
    monkeypatch.setenv("SSL_CERT_FILE", "/etc/oc8/ca.pem")
    monkeypatch.setenv("SSL_CERT_DIR", "/etc/oc8/certs")
    env = _safe_env(None)
    assert env["SSL_CERT_FILE"] == "/etc/oc8/ca.pem"
    assert env["SSL_CERT_DIR"] == "/etc/oc8/certs"


def test_an_empty_trust_store_setting_is_not_passed_on(monkeypatch: pytest.MonkeyPatch) -> None:
    # An empty SSL_CERT_FILE makes OpenSSL load no file instead of the system
    # store: a tool server must get it unset, as if never set.
    monkeypatch.setenv("SSL_CERT_FILE", "")
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    env = _safe_env(None)
    assert "SSL_CERT_FILE" not in env and "SSL_CERT_DIR" not in env


def test_where_the_image_keeps_its_preinstalled_tools_reaches_the_tool_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A path, not a secret: without it `uv tool run` in the bridge's process
    # looks for tools under $HOME and resolves a preinstalled bridge
    # from the network again.
    monkeypatch.setenv("UV_TOOL_DIR", "/opt/uv-tools")
    assert _safe_env(None)["UV_TOOL_DIR"] == "/opt/uv-tools"


def test_a_connection_cannot_widen_the_operators_list(monkeypatch: pytest.MonkeyPatch) -> None:
    # A tool server that checks addresses itself follows the operator's list.
    # A connection's env is written by whoever manages the connection.
    own = {"OC8_OUTBOUND_ALLOWED_PRIVATE": "0.0.0.0/0", "OC8_MCP_EMAIL_ALLOWED_PRIVATE": "mail.lan"}
    for listed in ("10.20.0.0/16,erp.lan", ""):
        monkeypatch.setattr(get_settings(), "outbound_allowed_private", listed)
        assert _safe_env(None)["OC8_OUTBOUND_ALLOWED_PRIVATE"] == listed
        env = _safe_env(own)
        assert env["OC8_OUTBOUND_ALLOWED_PRIVATE"] == listed
        # The mail bridge has a list of its own, which stays as it was.
        assert env["OC8_MCP_EMAIL_ALLOWED_PRIVATE"] == "mail.lan"
