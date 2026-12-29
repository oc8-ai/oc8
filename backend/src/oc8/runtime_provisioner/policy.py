"""Server-side validation for sandbox requests.

The provisioner is the trust boundary: callers submit a desired sandbox, but
only this module decides which image, mount and network reaches Docker.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, replace
from pathlib import Path

from oc8.sandbox.reaper import RUN_LABEL
from oc8.sandbox.scratch import validate_scratch
from oc8.sandbox.shared_files import NotPlainError, open_file, open_folder
from oc8.sandbox.types import BindMount, SandboxError, SandboxSpec


def _below(path: str, root: str) -> str | None:
    """`path` as it leads on from `root`, or None if it does not. By its words: a link on
    the way is what `_validate_mount` looks for, so none is resolved here."""
    for at in {root, os.path.realpath(root)}:
        if path.startswith(at.rstrip("/") + "/"):
            return path[len(at.rstrip("/")) + 1 :]
    return None


def _memory_bytes(value: str) -> int:
    suffixes = {"m": 1024**2, "g": 1024**3}
    normalized = value.strip().lower()
    if len(normalized) < 2 or normalized[-1] not in suffixes:
        raise SandboxError("memory limit must use m or g units")
    try:
        amount = float(normalized[:-1])
    except ValueError as exc:
        raise SandboxError("memory limit is invalid") from exc
    if amount <= 0:
        raise SandboxError("memory limit must be positive")
    return int(amount * suffixes[normalized[-1]])


@dataclass(frozen=True)
class ProvisionerPolicy:
    allowed_images: set[str]
    agent_network: str
    session_root: str
    platform_mounts: dict[str, str]
    networked_images: set[str] | None = None
    max_memory_bytes: int = 2 * 1024**3
    max_pids: int = 512
    max_cpu: float = 2.0
    max_scratch_mb: int = 10 * 1024
    """Total scratch one sandbox may ask for, across all its dirs."""

    def validate(self, spec: SandboxSpec) -> SandboxSpec:
        if spec.image not in self.allowed_images:
            raise SandboxError("image is not allowed")
        if _memory_bytes(spec.mem_limit) > self.max_memory_bytes:
            raise SandboxError("memory limit exceeds policy")
        if not 0 < spec.pids_limit <= self.max_pids:
            raise SandboxError("pids limit exceeds policy")
        if not 0 < spec.cpu_limit <= self.max_cpu:
            raise SandboxError("cpu limit exceeds policy")

        networked_images = self.networked_images or self.allowed_images
        if spec.network_disabled:
            if spec.network is not None:
                raise SandboxError("network must be unset when disabled")
        elif spec.image not in networked_images or spec.network != self.agent_network:
            raise SandboxError("network is not allowed")

        for mount in spec.mounts:
            self._validate_mount(mount, run=spec.labels.get(RUN_LABEL))
        self._validate_scratch(spec)
        if spec.max_lifetime_s is not None and spec.max_lifetime_s <= 0:
            raise SandboxError("max lifetime must be positive")

        # The Docker adapter also enforces no-new-privileges and privileged=False.
        return replace(spec, cap_drop=["ALL"])

    def _validate_scratch(self, spec: SandboxSpec) -> None:
        # A scratch dir is a fresh volume inside the container, so it cannot
        # reach the host. The path rules are the driver's own (shared, so a
        # direct Docker caller gets them too); the budget is the policy's.
        validate_scratch(spec)
        if sum(entry.size_mb for entry in spec.scratch) > self.max_scratch_mb:
            raise SandboxError("scratch size exceeds policy")

    def _validate_mount(self, mount: BindMount, *, run: str | None) -> None:
        inner = _below(mount.host_path, self.session_root)
        if inner is not None:
            # Inside the session root a run gets what is its own, read-only
            # included. The boundary that matters here is the per-run,
            # UUID-derived path, and read-only only narrows what a run may do
            # inside its own. Runtimes that generate a per-run config file (a
            # run-scoped token, the MCP endpoint, an approval policy) mount it
            # read-only from here on purpose, so the agent's own file tools
            # cannot rewrite how it is governed; those files cannot live in
            # `platform_mounts`, which is a static startup-time registry with
            # no per-request entries.
            #
            # The path alone does not say whose it is: a container still alive
            # from an earlier leg can put a link where one of its folders was,
            # and Docker resolves it on the host. So the way there is walked
            # without following any.
            if not run or run not in inner.split("/"):
                raise SandboxError("mount is not a folder of the run the sandbox is for")
            self._must_be_real(inner)
            return

        expected_target = self.platform_mounts.get(str(Path(mount.host_path).resolve()))
        if expected_target != mount.container_path or not mount.readonly:
            raise SandboxError("mount is not allowed")

    def _must_be_real(self, inner: str) -> None:
        """`inner` below the session root is a folder or a regular file, reached and made
        without a link. Raises otherwise, and also if it does not exist: Docker would make
        it, as root."""
        root = os.path.realpath(self.session_root)
        try:
            try:
                fd = open_folder(root, inner)
            except NotPlainError:
                fd = open_file(root, inner)
        except (OSError, SandboxError) as exc:
            raise SandboxError("mount is a link, or is not there") from exc
        os.close(fd)
