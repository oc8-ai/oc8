"""What a sandbox put into a folder it shares with oc8 is opened as itself or not at all."""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from oc8.sandbox.shared_files import (
    NotPlainError,
    list_files,
    open_file,
    open_folder,
    read_file,
    replace_file,
)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "file").write_text("GEHEIM")
    (tmp_path / "root" / "a" / "b").mkdir(parents=True)
    (tmp_path / "root" / "a" / "b" / "file").write_text("ours")
    return tmp_path / "root"


def _read(root: Path, path: str) -> bytes:
    return read_file(str(root), path, max_bytes=100)


def _descriptors() -> int:
    return len(os.listdir("/dev/fd"))


def test_a_file_is_read(root: Path) -> None:
    before = _descriptors()
    assert _read(root, "a/b/file") == b"ours"
    with pytest.raises(FileNotFoundError):
        _read(root, "a/b/none")
    with pytest.raises(FileNotFoundError):
        _read(root, "none/file")
    assert _descriptors() == before


@pytest.mark.parametrize("path", ["../outside/file", "a/../../outside/file", "/etc/hosts", "./a"])
def test_only_what_is_below_the_folder(root: Path, path: str) -> None:
    with pytest.raises(NotPlainError):
        _read(root, path)


@pytest.mark.parametrize("path", ["a/b/link", "a/link/file", "link/file"])
def test_no_link_is_followed_at_any_level(root: Path, path: str) -> None:
    outside = root.parent / "outside"
    os.symlink(
        outside / "file" if path.endswith("link") else outside, root / path.replace("/file", "")
    )
    before = _descriptors()
    with pytest.raises(NotPlainError):
        _read(root, path)
    with pytest.raises(NotPlainError):
        open_file(str(root), path, os.O_RDWR)
    assert _descriptors() == before


def test_a_link_as_the_folder_itself_is_refused(root: Path) -> None:
    os.symlink(root, root.parent / "link")
    with pytest.raises(NotPlainError):
        open_folder(str(root.parent / "link"))


def test_a_pipe_a_folder_and_a_device_are_no_files(root: Path) -> None:
    os.mkfifo(root / "pipe")
    got: list[Any] = []

    def run(call: Callable[[], Any]) -> None:
        try:
            got.append(call())
        except Exception as exc:
            got.append(type(exc))

    for call in (
        lambda: _read(root, "pipe"),
        lambda: open_file(str(root), "pipe", os.O_RDWR),
        lambda: _read(root, "a"),
        lambda: open_file("/dev", "null"),
    ):
        thread = threading.Thread(target=run, args=(call,), daemon=True)
        thread.start()
        thread.join(5)
    assert got == [NotPlainError] * 4


def test_no_more_is_read_than_allowed(root: Path) -> None:
    (root / "long").write_bytes(b"a" * 100 + b"b")
    with pytest.raises(NotPlainError):
        _read(root, "long")
    assert read_file(str(root), "long", max_bytes=3, tail=True) == b"aab"
    assert read_file(str(root), "long", max_bytes=101) == b"a" * 100 + b"b"


def test_folders_are_made_but_not_through_a_link(root: Path) -> None:
    os.close(open_folder(str(root), "a/new/deep", create=True))
    assert (root / "a" / "new" / "deep").is_dir()
    os.symlink(root.parent / "outside", root / "link")
    with pytest.raises(NotPlainError):
        open_folder(str(root), "link/new", create=True)
    assert os.listdir(root.parent / "outside") == ["file"]


def test_a_new_folder_follows_the_umask(root: Path) -> None:
    """Where oc8 and the container's user share a group, both have to write in it."""
    before = os.umask(0o002)
    try:
        os.close(open_folder(str(root), "shared", create=True))
    finally:
        os.umask(before)
    assert (root / "shared").stat().st_mode & 0o777 == 0o775


def test_a_refusal_does_not_say_where_the_folder_is(root: Path) -> None:
    """The message ends up on the run."""
    os.symlink(root, root.parent / "link")
    with pytest.raises(NotPlainError) as refused:
        open_folder(str(root.parent / "link"))
    assert "'link'" in str(refused.value) and str(root.parent) not in str(refused.value)


def test_a_terminal_does_not_become_ours(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[int] = []
    real = os.open

    def opens(path: str, flags: int, *args: Any, **kwargs: Any) -> int:
        seen.append(flags)
        return real(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", opens)
    _read(root, "a/b/file")
    assert seen[-1] & os.O_NOCTTY


def test_a_new_file_takes_the_place_of_a_link(root: Path) -> None:
    outside = root.parent / "outside" / "file"
    os.symlink(outside, root / "a" / "link")
    seen: list[int] = []
    replace_file(str(root), "a/link", b"new", prepare=lambda fd: seen.append(os.fstat(fd).st_ino))
    assert outside.read_text() == "GEHEIM"
    info = os.lstat(root / "a" / "link")
    assert (root / "a" / "link").read_text() == "new"
    assert (info.st_mode & 0o7777, [info.st_ino]) == (0o600, seen)


def test_a_file_that_could_not_be_written_leaves_nothing(root: Path) -> None:
    def fails(_fd: int) -> None:
        raise RuntimeError

    before = _descriptors()
    with pytest.raises(RuntimeError):
        replace_file(str(root), "a/b/file", b"new", prepare=fails)
    assert os.listdir(root / "a" / "b") == ["file"]
    assert _read(root, "a/b/file") == b"ours"
    assert _descriptors() == before


def test_the_list_names_only_files_of_the_folder(root: Path) -> None:
    os.symlink(root.parent / "outside", root / "a" / "folder")
    os.symlink(root.parent / "outside" / "file", root / "a" / "link")
    os.mkfifo(root / "a" / "pipe")
    assert [path for path, _ in list_files(str(root), "a")] == ["a/b/file"]
    assert list_files(str(root), "none") == []
    assert list_files(str(root), "a/folder") == []


def test_the_list_ends(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (root / "/".join("d" * 30)).mkdir(parents=True)
    (root / "/".join("d" * 30) / "file").write_text("")
    assert list_files(str(root), "d") == []
    monkeypatch.setattr("oc8.sandbox.shared_files._MAX_ENTRIES", 5)
    for n in range(20):
        (root / "a" / str(n)).write_text("")
    assert len(list_files(str(root), "a")) <= 5


def test_a_folder_swapped_at_any_moment_leads_nowhere(root: Path) -> None:
    ours, away, outside = root / "a" / "b", root / "a" / "away", root.parent / "outside"
    over = threading.Event()

    def swap() -> None:
        while not over.is_set():
            os.rename(ours, away)
            os.symlink(outside, ours)
            os.unlink(ours)
            os.rename(away, ours)

    thread = threading.Thread(target=swap)
    thread.start()
    read = refused = 0
    try:
        until = time.monotonic() + 3
        while time.monotonic() < until:
            try:
                assert _read(root, "a/b/file") == b"ours"
                read += 1
            except (NotPlainError, FileNotFoundError):
                refused += 1
    finally:
        over.set()
        thread.join()
    assert read and refused
