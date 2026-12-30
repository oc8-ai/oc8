"""Exec output against a daemon that answers fast.

A fake daemon on a local port, because the point is the packet layout a real
one produces only now and then: the response headers of an exec and its first
output arriving together, in one read of the client.
"""

from __future__ import annotations

import datetime as dt
import io
import json
import struct
import tarfile
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any

import pytest

from oc8.sandbox import reaper
from oc8.sandbox.docker_client import SandboxDockerClient
from oc8.sandbox.docker_driver import DockerSandboxDriver
from oc8.sandbox.types import SandboxHandle

pytestmark = pytest.mark.asyncio

_HANDLE = SandboxHandle(container_id="c1", image="alpine:latest")


def _frame(stream: int, data: bytes) -> bytes:
    return struct.pack(">BxxxL", stream, len(data)) + data


class _Daemon(ThreadingHTTPServer):
    daemon_threads = True
    #: What an exec answers, in one write with the response headers.
    frames = b""
    exit_code = 0
    #: Sent this long after the first write, as a slow command would.
    late_frames = b""
    late_after_s = 0.0
    labels: dict[str, str]


class _Handler(BaseHTTPRequestHandler):
    server: _Daemon

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def _json(self, body: object) -> None:
        raw = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        if self.path.endswith("/version"):
            self._json({"ApiVersion": "1.43"})
        elif "/exec/" in self.path:
            self._json({"ExitCode": self.server.exit_code, "Running": False})
        elif "/containers/json" in self.path:
            self._json([{"Id": "c1"}])
        else:
            self._json(
                {
                    "Id": "c1",
                    "Name": "/oc8-c1",
                    "State": {"Status": "running"},
                    "Config": {"User": "1000", "Labels": self.server.labels},
                }
            )

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if not self.path.endswith("/start"):
            self._json({"Id": "e1"})
            return
        self.wfile.write(
            b"HTTP/1.1 101 UPGRADED\r\n"
            b"Content-Type: application/vnd.docker.raw-stream\r\n"
            b"Connection: Upgrade\r\nUpgrade: tcp\r\n\r\n" + self.server.frames
        )
        if self.server.late_frames:
            time.sleep(self.server.late_after_s)
            self.wfile.write(self.server.late_frames)
        self.close_connection = True


@pytest.fixture
def daemon(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Daemon]:
    server = _Daemon(("127.0.0.1", 0), _Handler)
    server.labels = {}
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("DOCKER_HOST", f"tcp://127.0.0.1:{server.server_address[1]}")
    monkeypatch.delenv("DOCKER_TLS_VERIFY", raising=False)
    monkeypatch.delenv("DOCKER_CERT_PATH", raising=False)
    yield server
    server.shutdown()
    server.server_close()


async def test_exec_keeps_output_that_arrives_with_the_headers(daemon: _Daemon) -> None:
    daemon.frames = _frame(1, b"hello\n") + _frame(2, b"warned\n")
    daemon.exit_code = 3
    result = await DockerSandboxDriver().exec(_HANDLE, ["x"])
    assert (result.exit_code, result.output) == (3, "hello\nwarned\n")


async def test_exec_keeps_the_start_of_a_long_output(daemon: _Daemon) -> None:
    """More than one client buffer: here only the beginning went missing, so
    nothing about the result looked wrong."""
    lines = [f"line {i}\n".encode() for i in range(5000)]
    daemon.frames = b"".join(_frame(1, line) for line in lines)
    result = await DockerSandboxDriver().exec(_HANDLE, ["x"])
    assert result.output == b"".join(lines).decode()


async def test_fs_read_keeps_content_that_arrives_with_the_headers(daemon: _Daemon) -> None:
    daemon.frames = _frame(1, b"content") + _frame(2, b"noise")
    assert await DockerSandboxDriver().fs_read(_HANDLE, "/f") == b"content"


async def test_get_archive_keeps_a_tar_that_arrives_with_the_headers(daemon: _Daemon) -> None:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        info = tarfile.TarInfo("./ok.txt")
        info.size = 3
        tar.addfile(info, io.BytesIO(b"ok\n"))
    daemon.frames = _frame(1, buf.getvalue())
    data = await DockerSandboxDriver().get_archive(_HANDLE, "/out")
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        assert tar.getnames() == ["ok.txt"]


async def test_the_reaper_reads_an_exit_time_that_arrives_with_the_headers(
    daemon: _Daemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[dt.datetime | None] = []
    real = reaper._command_finished_at

    async def spy(container: Any) -> dt.datetime | None:
        seen.append(await real(container))
        return None

    monkeypatch.setattr(reaper, "_command_finished_at", spy)
    daemon.labels = {"oc8.sandbox": "1"}
    daemon.frames = _frame(1, b"1700000000\n")
    await reaper.reap_orphaned_containers()
    assert seen == [dt.datetime.fromtimestamp(1700000000, tz=dt.UTC)]


async def test_a_command_may_stay_silent_longer_than_the_client_timeout(
    daemon: _Daemon,
) -> None:
    """The client's timeout is for a daemon that does not answer. A command
    that prints nothing for a while is not that."""
    driver = DockerSandboxDriver()
    driver._client.api.timeout = 0.3
    daemon.frames = _frame(1, b"first\n")
    daemon.late_frames = _frame(1, b"second\n")
    daemon.late_after_s = 1.0
    assert (await driver.exec(_HANDLE, ["x"])).output == "first\nsecond\n"


@pytest.mark.parametrize(
    ("address", "said"), [("http+docker://ssh", 1), ("http+docker://localhost", 0)]
)
async def test_the_driver_says_once_that_the_loss_is_there_over_ssh(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, address: str, said: int
) -> None:
    client = SimpleNamespace(api=SimpleNamespace(base_url=address))
    monkeypatch.setattr(SandboxDockerClient, "from_env", lambda: client)
    with caplog.at_level("WARNING"):
        DockerSandboxDriver()
    assert sum("over ssh" in r.getMessage() for r in caplog.records) == said
