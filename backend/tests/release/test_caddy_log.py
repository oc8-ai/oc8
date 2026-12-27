"""What the shipped Caddy writes when it cannot pass a request on, which it does for each
page that is open while the backend restarts. By the real image: which fields such a line
has is Caddy's to decide."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from testcontainers.core.container import DockerContainer

REPO_ROOT = Path(__file__).resolve().parents[3]
CHART = REPO_ROOT / "deploy" / "helm" / "oc8"
SECRET = "GEHEIM-4711"


def _rendered(*args: str) -> list[dict[str, Any]]:
    if shutil.which("helm") is None:
        pytest.skip("helm is not installed")
    values = str(CHART / "ci.values.yaml")
    command = ["helm", "template", "oc8", str(CHART), "-f", values, *args]
    said = subprocess.run(command, capture_output=True, text=True, check=True).stdout
    return [one for one in yaml.safe_load_all(said) if one]


def _of_the_chart() -> str:
    [config] = [
        one
        for one in _rendered()
        if one["kind"] == "ConfigMap" and "Caddyfile" in (one.get("data") or {})
    ]
    return str(config["data"]["Caddyfile"])


@pytest.fixture(params=["root", "chart"])
def caddy(request: pytest.FixtureRequest) -> Iterator[DockerContainer]:
    """With no backend and no frontend behind it."""
    if request.param == "root":
        caddyfile = (REPO_ROOT / "Caddyfile").read_text(encoding="utf-8")
    else:
        caddyfile = _of_the_chart()
    # Not mounted: the containers may run where this folder is not.
    start = 'printf %s "$FILE" > /etc/caddy/Caddyfile && exec caddy run -c /etc/caddy/Caddyfile'
    container = (
        DockerContainer("docker.io/library/caddy:2")
        .with_env("FILE", caddyfile)
        .with_env("OC8_DOMAIN", ":80")
        .with_exposed_ports(80)
        .with_command(["sh", "-c", start])
    )
    with container:
        yield container


def test_no_secret_is_in_the_line_of_a_request_that_failed(caddy: DockerContainer) -> None:
    base = f"http://{caddy.get_container_host_ip()}:{caddy.get_exposed_port(80)}"
    paths = {
        f"/api/v1/events/ws?token={SECRET}": "/api/v1/events/ws",
        f"/api/v1/world/search?q={SECRET}&x=a?b": "/api/v1/world/search",
        f"/api/v1/webhooks/{SECRET}": "/api/v1/webhooks/",
        f"/api/v1/webhooks/{SECRET}?a={SECRET}": "/api/v1/webhooks/",
        f"/api/v1/webhooks%2F{SECRET}": "/api/v1/webhooks%2F",
        f"/api/v1/oauth/x/callback?code={SECRET}&state={SECRET}": "/api/v1/oauth/x/callback",
        f"/reset-password?token={SECRET}": "/reset-password",
        "/api/v1/agents/7/runs": "/api/v1/agents/7/runs",
    }
    sent = {
        "Authorization": f"Bearer {SECRET}",
        "Cookie": f"oc8={SECRET}",
        "Referer": f"{base}/reset-password?token={SECRET}",
        "X-Telegram-Bot-Api-Secret-Token": SECRET,
        "Upgrade": "websocket",
        "Connection": "Upgrade",
    }
    until = time.monotonic() + 30
    while time.monotonic() < until:
        try:
            httpx.get(base, timeout=5)
            break
        except httpx.TransportError:
            time.sleep(0.1)
    for path in paths:
        assert httpx.get(f"{base}{path}", headers=sent, timeout=30).status_code == 502

    said = "".join(part.decode() for part in caddy.get_logs())
    assert SECRET not in said
    failed = [json.loads(line) for line in said.splitlines() if '"request"' in line][1:]
    assert [one["request"]["uri"] for one in failed] == [*paths.values()]
    for one in failed:
        # Enough to find out what is wrong.
        assert one["level"] == "error" and one["status"] == 502 and one["msg"]
        assert one["request"]["method"] == "GET" and one["request"]["host"]


def test_a_new_caddyfile_reaches_the_pod() -> None:
    """Mounted by `subPath`, it does not by itself."""

    def pod(*args: str) -> Any:
        [one] = [
            one
            for one in _rendered(*args)
            if one["kind"] == "Deployment" and one["metadata"]["name"].endswith("-caddy")
        ]
        return one["spec"]["template"]["metadata"]["annotations"]

    assert pod() == pod()
    assert pod() != pod("--set", "fullnameOverride=other")


def test_the_label_goes_with_the_file() -> None:
    """`docker compose up` leaves a running Caddy alone, with the old file, unless something
    of the service changed: so each change of the file has to change the label."""
    service = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text())["services"]["caddy"]
    now = hashlib.sha256((REPO_ROOT / "Caddyfile").read_bytes()).hexdigest()[:12]
    assert service["labels"]["ai.oc8.caddyfile"] == now, f'set ai.oc8.caddyfile to "{now}"'
