"""Files in a folder that a sandbox can write too, opened from outside it.

With a folder mounted writable, the sandbox decides what lies at every path below it, and
it can change that at any moment: a link is resolved here, with the rights of this process
and among its files, a pipe holds whoever opens it, a file has no end. So nothing below
such a folder is opened by its whole path. Every folder on the way is opened by itself,
within the one before, without following a link, and what is looked at is what was opened.
Checking a path first (`realpath`, `lstat`) does not do: it may be another one by then.

The folder itself (`root`) is the caller's to vouch for: a mount can not be replaced from
within the sandbox.
"""

from __future__ import annotations

import errno
import logging
import os
import stat
import uuid
from collections.abc import Callable

from oc8.sandbox.types import SandboxError

logger = logging.getLogger(__name__)

_FOLDER = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
#: What opening a link, or something else than was asked for, says.
_NOT_PLAIN = frozenset({errno.ELOOP, errno.ENOTDIR, errno.ENXIO, errno.EISDIR, errno.EOPNOTSUPP})
#: How deep and how many `list_files` looks at.
_MAX_DEPTH = 8
_MAX_ENTRIES = 10_000


class NotPlainError(SandboxError):
    """There is something, but not a file or folder of the sandbox's own that can be used."""


def _open(name: str, flags: int, *, within: int | None = None) -> int:
    try:
        return os.open(name, flags, dir_fd=within)
    except OSError as exc:
        if exc.errno in _NOT_PLAIN:
            raise NotPlainError(
                f"{os.path.basename(name)!r} is a link or not what it should be"
            ) from None
        raise


def _parts(path: str) -> list[str]:
    parts = [part for part in path.split("/") if part]
    if ".." in parts or "." in parts or path.startswith("/"):
        raise NotPlainError(f"{path!r} does not lead into the folder")
    return parts


def open_folder(root: str, path: str = "", *, create: bool = False) -> int:
    """A descriptor of the folder `path` below `root`. `create`: what is missing is made."""
    fd = _open(root, _FOLDER)
    try:
        for part in _parts(path):
            if create:
                try:
                    os.mkdir(part, dir_fd=fd)
                except FileExistsError:
                    pass
            inner = _open(part, _FOLDER, within=fd)
            os.close(fd)
            fd = inner
    except BaseException:
        os.close(fd)
        raise
    return fd


def open_file(root: str, path: str, flags: int = os.O_RDONLY) -> int:
    """A descriptor of the regular file `path` below `root`. FileNotFoundError as usual."""
    folder, _, name = path.rpartition("/")
    within = open_folder(root, folder)
    try:
        # O_NONBLOCK: a pipe is refused below, not waited for. Files do not mind it.
        flags |= os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY
        fd = _open(name, flags, within=within)
    finally:
        os.close(within)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise NotPlainError(f"{path!r} is not a regular file")
    return fd


def read_file(root: str, path: str, *, max_bytes: int, tail: bool = False) -> bytes:
    """The bytes of the regular file `path` below `root`. More than `max_bytes`: refused, or
    with `tail` only the last ones."""
    with os.fdopen(open_file(root, path), "rb") as file:
        size = os.fstat(file.fileno()).st_size
        if size > max_bytes and tail:
            file.seek(size - max_bytes)
        # It may be growing.
        data = file.read(max_bytes if tail else max_bytes + 1)
    if len(data) > max_bytes:
        raise NotPlainError(f"{path!r} has more than {max_bytes} bytes")
    return data


def replace_file(
    root: str, path: str, data: bytes, *, prepare: Callable[[int], None] | None = None
) -> None:
    """Put a new file with `data`, for its owner only, at `path` below `root`, in place of
    whatever is there: a link is replaced, not followed. Whoever reads sees the old or the
    new one. `prepare` gets the descriptor before anybody can see the file."""
    folder, _, name = path.rpartition("/")
    within = open_folder(root, folder)
    try:
        new = f".{name}.{uuid.uuid4().hex}"
        fd = os.open(
            new, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=within
        )
        try:
            with os.fdopen(fd, "wb") as file:
                file.write(data)
                file.flush()
                if prepare is not None:
                    prepare(file.fileno())
            os.replace(new, name, src_dir_fd=within, dst_dir_fd=within)
        except BaseException:
            try:
                os.unlink(new, dir_fd=within)
            except FileNotFoundError:
                pass
            raise
    finally:
        os.close(within)


def list_files(root: str, path: str) -> list[tuple[str, os.stat_result]]:
    """The regular files in the folder `path` below `root` and in its folders, by their paths
    below `root`. No link is followed. Of a tree too deep or too large, only a part. What can
    not be read is left out, unless it is the folder itself. All of it is logged."""
    found: list[tuple[str, os.stat_result]] = []
    unread: list[str] = []
    too_deep: list[str] = []
    left = _MAX_ENTRIES
    folders = [path]
    while folders:
        folder = folders.pop()
        try:
            fd = open_folder(root, folder)
        except (FileNotFoundError, NotPlainError):
            continue
        except OSError:
            if folder == path:
                raise
            unread.append(folder)
            continue
        try:
            with os.scandir(fd) as entries:
                for entry in entries:
                    if left == 0:
                        folders.clear()
                        logger.warning("%s: more than %d entries in %r", root, _MAX_ENTRIES, path)
                        break
                    left -= 1
                    inner = f"{folder}/{entry.name}"
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    except OSError:
                        unread.append(inner)
                        continue
                    if stat.S_ISREG(info.st_mode):
                        found.append((inner, info))
                    elif stat.S_ISDIR(info.st_mode):
                        (folders if inner.count("/") < _MAX_DEPTH else too_deep).append(inner)
        finally:
            os.close(fd)
    for what, paths in (("could not be read", unread), ("lie too deep", too_deep)):
        if paths:
            logger.warning(
                "%s: %d entries %s and are left out, one is %r", root, len(paths), what, paths[0]
            )
    return found
