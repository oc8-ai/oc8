"""Validation for sandbox bind mounts.

A mount is the one way a sandbox can reach the host filesystem, so it is checked
against a single allowed root -- by RESOLVED path, because `..` and a symlink
both defeat a textual prefix test.

That says where a path leads now. A sandbox that can write a folder can put a link in it
at any time, so what a run mounts from the session root is looked at once more by the
Docker driver, after nothing is left that could change it (`require_real`).
"""

from __future__ import annotations

import os

from oc8.sandbox.shared_files import NotPlainError, open_file, open_folder
from oc8.sandbox.types import BindMount, SandboxError


def validate_mounts(mounts: list[BindMount], *, allowed_root: str) -> list[BindMount]:
    """Return ``mounts`` unchanged, or raise if any of them escapes the root."""
    root = os.path.realpath(allowed_root)
    for mount in mounts:
        if not os.path.isabs(mount.container_path):
            raise SandboxError(f"container path must be absolute: {mount.container_path!r}")
        resolved = os.path.realpath(mount.host_path)
        if resolved != root and not resolved.startswith(root + os.sep):
            raise SandboxError(f"mount {mount.host_path!r} resolves outside {root!r}")
    return mounts


def below(path: str, root: str) -> str | None:
    """``path`` as it leads on from ``root``, or None if it does not. By its words, whether
    they name the root or, where it is a link itself, what it stands for."""
    for at in (root, os.path.realpath(root)):
        prefix = at.rstrip("/") + "/"
        if path.startswith(prefix):
            return path[len(prefix) :]
    return None


def require_real(mounts: list[BindMount], *, session_root: str) -> None:
    """Raise unless every source below ``session_root`` is a folder or a regular file that
    is reached and made without a link: Docker follows one on the host. What is not there
    is refused as well, since Docker would make it, as root."""
    root = os.path.realpath(session_root)
    for mount in mounts:
        inner = below(mount.host_path, session_root)
        if inner is None:
            continue
        try:
            try:
                fd = open_folder(root, inner)
            except NotPlainError:
                fd = open_file(root, inner)
        except NotPlainError as exc:
            raise SandboxError(
                "mount below the session root is a link or no folder or file"
            ) from exc
        except OSError as exc:
            raise SandboxError(
                "mount below the session root can not be read here "
                f"({exc.strerror}): the session root has to be mounted at the same path"
            ) from exc
        os.close(fd)
