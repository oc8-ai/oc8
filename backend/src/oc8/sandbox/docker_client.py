"""The Docker client every sandbox call goes through.

docker-py reads an exec's output from the raw socket under the buffered
reader that parsed the response headers. Output that arrived in the same read
as the headers is still in that buffer, and docker-py never looks there: a
short output comes back empty and a long one without its beginning, with the
right exit code either way. It needs a daemon that starts the command before
this process gets to read, so it shows as a rare, load-dependent loss.
"""

from __future__ import annotations

import struct
from collections.abc import Iterator
from typing import Any

import docker
from docker.api.client import APIClient
from docker.utils.socket import STDOUT, consume_socket_output, demux_adaptor

_FRAME_HEADER_BYTES = 8
_READ_BYTES = 64 * 1024
_OVER_SSH = "http+docker://ssh"


def _frames(reader: Any, tty: bool) -> Iterator[tuple[int, bytes]]:
    """(stream, data) read through ``reader``, until the daemon closes."""
    if tty:
        while data := reader.read1(_READ_BYTES):
            yield STDOUT, data
        return
    while len(header := reader.read(_FRAME_HEADER_BYTES)) == _FRAME_HEADER_BYTES:
        stream, left = struct.unpack(">BxxxL", header)
        while left > 0:
            data = reader.read1(min(left, _READ_BYTES))
            if not data:
                return
            left -= len(data)
            yield stream, data


class _BufferedExecAPIClient(APIClient):  # type: ignore[misc]
    def _read_from_socket(
        self, response: Any, stream: bool, tty: bool = True, demux: bool = False
    ) -> Any:
        if self.base_url.startswith(_OVER_SSH):
            # Another response object, without the buffered reader used here.
            return super()._read_from_socket(response, stream, tty=tty, demux=demux)
        # A command may print nothing for longer than the client's timeout.
        self._disable_socket_timeout(self._get_raw_response_socket(response))
        frames = _frames(response.raw._fp.fp, tty)
        output = (demux_adaptor(*f) for f in frames) if demux else (data for _, data in frames)
        if stream:
            return output
        try:
            return consume_socket_output(output, demux=demux)
        finally:
            response.close()


class SandboxDockerClient(docker.DockerClient):  # type: ignore[name-defined,misc]
    """``docker.DockerClient`` whose exec returns all of the output. Build it
    with ``from_env()``, as the plain one."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.api = _BufferedExecAPIClient(*args, **kwargs)


def goes_over_ssh(client: Any) -> bool:
    """Whether the loss described above can still happen."""
    return str(client.api.base_url).startswith(_OVER_SSH)
