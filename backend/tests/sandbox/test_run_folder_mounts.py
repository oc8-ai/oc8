"""A run's own folder, mounted into a sandbox by the Docker driver: nothing left over from
an earlier leg may still write it, and the way there leads through no link."""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import docker
import pytest

from oc8.config import get_settings
from oc8.sandbox.docker_driver import DockerSandboxDriver
from oc8.sandbox.reaper import RUN_LABEL
from oc8.sandbox.types import BindMount, SandboxError, SandboxHandle, SandboxSpec

pytestmark = pytest.mark.asyncio


class World:
    def __init__(self, root: Path) -> None:
        self.driver = DockerSandboxDriver()
        self.client = docker.from_env()  # type: ignore[attr-defined]
        self.root = root
        self.run = str(uuid.uuid4())
        self.session = self.folder(self.run)
        self.started: list[SandboxHandle] = []

    def folder(self, run: str) -> Path:
        session = self.root / "sessions" / "an-agent" / run
        (session / "agent").mkdir(parents=True)
        return session

    async def start(self, *mounts: BindMount, run: str | None = None) -> SandboxHandle:
        handle = await self.driver.provision(
            SandboxSpec(
                image="alpine:latest",
                command=["sleep", "300"],
                labels={RUN_LABEL: run or self.run},
                mounts=list(mounts),
            )
        )
        self.started.append(handle)
        return handle

    def mounts(self) -> list[BindMount]:
        """As a runtime asks for them: the session, and a folder of it once more."""
        return [
            BindMount(str(self.session), "/workspace", readonly=False),
            BindMount(str(self.session / "agent"), "/workspace/agent", readonly=False),
        ]

    def alive(self, handle: SandboxHandle) -> bool:
        try:
            return bool(self.client.containers.get(handle.container_id).status == "running")
        except docker.errors.NotFound:
            return False


@pytest.fixture
async def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    monkeypatch.setenv("OC8_RUNTIME_SESSION_ROOT", str(tmp_path))
    get_settings.cache_clear()
    made = World(tmp_path)
    yield made
    monkeypatch.undo()
    for handle in made.started:
        await made.driver.teardown(handle)
    get_settings.cache_clear()


async def test_a_leftover_that_can_write_the_folder_is_removed_first(world: World) -> None:
    whole = await world.start(world.mounts()[0])
    new = await world.start(*world.mounts())
    assert not world.alive(whole)
    assert world.alive(new)


async def test_what_runs_beside_it_for_the_same_run_stays(world: World) -> None:
    """A preview, an office sandbox, a helper that only reads: none of them can change what
    is mounted. Nor is another run's container any of this run's business."""
    elsewhere = world.root / world.run
    elsewhere.mkdir()
    other = str(uuid.uuid4())
    beside = [
        await world.start(),
        await world.start(BindMount(str(world.session), "/in", readonly=True)),
        await world.start(BindMount(str(elsewhere), "/workspace", readonly=False)),
        await world.start(
            BindMount(str(world.folder(other)), "/workspace", readonly=False), run=other
        ),
    ]
    new = await world.start(*world.mounts())
    assert [world.alive(one) for one in [*beside, new]] == [True] * 5

    # One without mounts removes nobody.
    await world.start()
    assert world.alive(new)


async def test_the_container_of_another_installation_stays(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two of them on one host may even share a folder: neither clears up after the other."""
    monkeypatch.setenv("OC8_DEPLOYMENT_NAMESPACE", "other")
    get_settings.cache_clear()
    theirs = await world.start(world.mounts()[0])
    monkeypatch.delenv("OC8_DEPLOYMENT_NAMESPACE")
    get_settings.cache_clear()
    await world.start(*world.mounts())
    await world.driver.remove_leftovers(world.run, str(world.session))
    assert world.alive(theirs)


async def test_leftovers_can_be_removed_before_anything_is_provisioned(world: World) -> None:
    whole = await world.start(world.mounts()[0])
    reads = await world.start(BindMount(str(world.session), "/in", readonly=True))
    inner = BindMount(str(world.session / "agent"), "/workspace/agent", readonly=False)
    part = await world.start(inner, run=world.run)
    assert not world.alive(whole)
    await world.driver.remove_leftovers(world.run, str(world.session))
    assert [world.alive(one) for one in (reads, part)] == [True, False]
    # A run that never had one.
    await world.driver.remove_leftovers(str(uuid.uuid4()), str(world.root / "nowhere"))


async def test_a_leftover_that_does_not_go_away_keeps_the_new_one_out(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    leftover = await world.start(world.mounts()[0])

    def stays(self: Any, **kwargs: Any) -> None:
        raise docker.errors.APIError("no")

    with monkeypatch.context() as patched:
        patched.setattr("docker.models.containers.Container.remove", stays)
        with pytest.raises(SandboxError, match="earlier"):
            await world.start(*world.mounts())
    assert world.alive(leftover)


async def test_what_the_leftover_swapped_in_time_is_seen(world: World) -> None:
    """Looked at after it is gone, so nobody changes it between the look and the mount."""
    theirs = world.folder(str(uuid.uuid4()))
    leftover = await world.start(world.mounts()[0])
    link = f"mv /workspace/agent /workspace/a && ln -s ../{theirs.name}/agent /workspace/agent"
    done = await world.driver.exec(leftover, ["sh", "-c", link])
    assert done.exit_code == 0, done.output
    for _ in range(50):
        if (world.session / "agent").is_symlink():
            break
        await asyncio.sleep(0.1)
    with pytest.raises(SandboxError, match="link"):
        await world.start(world.mounts()[1])
    assert not world.alive(leftover)


@pytest.mark.parametrize("what", ["missing", "pipe"])
async def test_what_is_no_folder_or_file_is_not_mounted(world: World, what: str) -> None:
    source = world.session / what
    if what == "pipe":
        os.mkfifo(source)
    with pytest.raises(SandboxError, match="session root"):
        await world.start(BindMount(str(source), "/x", readonly=True))
    assert what == "pipe" or not source.exists()


async def test_the_session_root_may_be_a_link_itself(
    world: World, monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """The operator's own choice (macOS: /var), not something a sandbox put there."""
    link = tmp_path_factory.mktemp("link") / "root"
    link.symlink_to(world.root)
    monkeypatch.setenv("OC8_RUNTIME_SESSION_ROOT", str(link))
    get_settings.cache_clear()
    inner = world.session.relative_to(world.root)
    through_link = await world.start(BindMount(str(link / inner), "/workspace", readonly=False))
    assert world.alive(through_link)
    by_its_real_name = await world.start(BindMount(str(world.session), "/workspace"))
    assert world.alive(by_its_real_name)
    assert not world.alive(through_link), "the same folder, whatever it is called"
