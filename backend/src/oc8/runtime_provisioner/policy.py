"""Server-side validation for sandbox requests.

The provisioner is the trust boundary: callers submit a desired sandbox, but
only this module decides which image, mount and network reaches Docker.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, replace
from pathlib import Path

from oc8.sandbox.mounts import below
from oc8.sandbox.reaper import RUN_LABEL
from oc8.sandbox.scratch import validate_scratch
from oc8.sandbox.types import BindMount, SandboxError, SandboxSpec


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


def _is_id(value: str) -> bool:
    try:
        return str(uuid.UUID(value)) == value
    except ValueError:
        return False


def _in_folder_of(run: str | None, inner: str) -> bool:
    """Whether a path below the session root lies in the run's folder. There are two places
    for it: the root itself (`oc8.runtime.workspace.workspace_root`), and a folder for each
    agent. The id has to be in the run's place; somewhere else in the path it only says that
    somebody named a folder so."""
    if not run or not _is_id(run):
        return False
    match inner.split("/"):
        case [first, *rest] if first == run:
            pass
        case ["sessions", agent, own, *rest] if own == run and agent != run and _is_id(agent):
            pass
        case _:
            return False
    return ".." not in rest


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

    def validate_folder(self, path: str, *, run: str) -> None:
        inner = below(path, self.session_root)
        if inner is None or not _in_folder_of(run, inner):
            raise SandboxError("not a folder of the run")

    def _validate_mount(self, mount: BindMount, *, run: str | None) -> None:
        inner = below(mount.host_path, self.session_root)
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
            # The path alone does not say where it leads: a container still
            # alive from an earlier leg can put a link where one of its folders
            # was. The driver removes such a container first and looks then
            # (`DockerSandboxDriver.provision`).
            if not _in_folder_of(run, inner):
                raise SandboxError("mount is not a folder of the run the sandbox is for")
            return

        expected_target = self.platform_mounts.get(str(Path(mount.host_path).resolve()))
        if expected_target != mount.container_path or not mount.readonly:
            raise SandboxError("mount is not allowed")
