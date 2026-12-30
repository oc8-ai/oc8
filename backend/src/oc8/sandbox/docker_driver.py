"""Docker-backed SandboxDriver (v1) — talks to the host daemon via docker-py.

All blocking docker-py calls run on a dedicated, bounded thread pool so the
event loop is never blocked. Containers get ONLY spec.env — never the host
environment — so oc8/provider secrets cannot leak into a sandbox."""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import io
import logging
import os
import posixpath
import tarfile
import tempfile
import time
from collections.abc import Callable, Iterator
from typing import IO, Any

import docker
from docker.errors import NotFound
from docker.models.containers import Container
from docker.types import DriverConfig, Mount

from oc8.config import get_settings
from oc8.sandbox.docker_client import SandboxDockerClient, goes_over_ssh
from oc8.sandbox.linger import (
    MARKER_DIR,
    READ_EXIT_COMMAND,
    archive_command,
    archive_error,
    lingering_command,
    parse_exit,
    relative_archive,
    tar_succeeded,
)
from oc8.sandbox.mounts import below, require_real
from oc8.sandbox.scratch import validate_scratch
from oc8.sandbox.types import (
    ArchiveTooLarge,
    ExecResult,
    SandboxError,
    SandboxHandle,
    SandboxSpec,
    ScratchDir,
)

logger = logging.getLogger(__name__)

#: Every container/label filter that acts on "ours" must match on both of
#: these -- see oc8.sandbox.reaper. NAMESPACE_LABEL is deliberately NOT part
#: of the Docker-side list filter reap uses (a container built before this
#: label existed would then be invisible forever); it is compared in Python
#: instead, with a missing label read as the default namespace.
NAMESPACE_LABEL = "oc8.namespace"

#: Unix time after which the reaper removes the container whatever its run
#: says. Stamped from ``SandboxSpec.max_lifetime_s``; see oc8.sandbox.reaper.
EXPIRES_LABEL = "oc8.expires-at"


def _labels(extra: dict[str, str], *, max_lifetime_s: int | None = None) -> dict[str, str]:
    # Ours-ness labels last, so a caller-supplied `spec.labels` entry of the
    # same key can never spoof which sandbox/namespace a container claims to
    # belong to. The deadline likewise comes only from `max_lifetime_s`: a
    # spec label of that key is dropped, never trusted.
    labels = {k: v for k, v in extra.items() if k != EXPIRES_LABEL}
    if max_lifetime_s is not None:
        labels[EXPIRES_LABEL] = str(int(time.time()) + int(max_lifetime_s))
    return {**labels, "oc8.sandbox": "1", NAMESPACE_LABEL: get_settings().deployment_namespace}


def _scratch_mount(scratch: ScratchDir, *, sized: bool, labels: dict[str, str]) -> Mount:
    """An anonymous volume for one scratch dir.

    Anonymous, so it is created with the container and removed with it
    (``remove(v=True)``). ``sized`` asks the local volume driver for a quota,
    which it grants only on a quota-capable backing filesystem (xfs with
    ``pquota``); elsewhere the daemon refuses the create and the driver retries
    unsized -- see ``DockerSandboxDriver._create``. The volume carries the
    container's labels, so a leaked one can be found and attributed.
    """
    driver_config = DriverConfig("local", {"size": f"{scratch.size_mb}m"}) if sized else None
    return Mount(
        target=scratch.path,
        source=None,
        type="volume",
        # Start empty, like an emptyDir: Docker would otherwise copy the
        # image's own files at that path into a fresh volume.
        no_copy=True,
        driver_config=driver_config,
        labels=labels,
    )


def _scratch_modes(scratch: tuple[ScratchDir, ...]) -> bytes:
    """A tar that makes every scratch dir mode 1777, owned by root.

    A fresh volume over a path the image lacks is root's and 0755, which a
    runtime image running as its own uid cannot write. Kubernetes' emptyDir is
    world-writable too; the sticky bit, as on /tmp, keeps one user from
    deleting another's files in it.
    """
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for entry in scratch:
            info = tarfile.TarInfo(name=entry.path.strip("/"))
            info.type = tarfile.DIRTYPE
            info.mode = 0o1777
            info.mtime = int(time.time())
            tar.addfile(info)
    return buf.getvalue()


def _quota_refused(exc: BaseException) -> bool:
    return "quota" in str(exc).lower()


#: Above this, an archive read from Docker is spooled to a temporary file
#: instead of held in memory while it is rewritten.
_SPOOL_IN_MEMORY_BYTES = 8 * 1024 * 1024


def _spool_capped(chunks: Iterator[bytes], max_bytes: int) -> IO[bytes]:
    """Copy Docker's archive stream into a spooled file, stopping at the cap.

    The stream is abandoned at the first chunk that crosses ``max_bytes``:
    nothing past it is read, and nothing past one chunk is buffered.
    """
    spool: IO[bytes] = tempfile.SpooledTemporaryFile(max_size=_SPOOL_IN_MEMORY_BYTES)
    total = 0
    try:
        for chunk in chunks:
            total += len(chunk)
            if total > max_bytes:
                raise ArchiveTooLarge(f"archive exceeds {max_bytes} bytes")
            spool.write(chunk)
    except BaseException:
        spool.close()
        close = getattr(chunks, "close", None)
        if callable(close):
            close()
        raise
    spool.seek(0)
    return spool


def _archive_cap(max_bytes: int | None) -> int:
    return max_bytes if max_bytes is not None else get_settings().sandbox_archive_max_bytes


#: Sensible default per-call exec timeout (seconds) for callers that want one
#: (e.g. the Slice 3 coding loop). ``exec`` itself defaults its ``timeout``
#: kwarg to ``None`` (no timeout) to keep existing callers/tests unchanged;
#: callers that want protection against hung commands should pass
#: ``timeout=DEFAULT_EXEC_TIMEOUT`` explicitly.
DEFAULT_EXEC_TIMEOUT = 300


def registry_host_of(image: str) -> str:
    """The registry host an image reference pulls from.

    A name with no registry (`alpine:latest`) is Docker Hub. The host is the
    first path segment when that segment contains a dot, a colon, or is
    `localhost`. The tag colon after the last slash is not part of the host.
    """
    name = image.split("@", 1)[0]
    slash = name.find("/")
    if slash < 0:
        return "docker.io"
    first = name[:slash]
    if first == "localhost" or "." in first or ":" in first:
        return first
    return "docker.io"


def _split_image_ref(image: str) -> tuple[str, str | None]:
    name = image.split("@", 1)[0]
    slash = name.rfind("/")
    colon = name.rfind(":")
    if colon > slash:
        return name[:colon], name[colon + 1 :]
    return name, None


def _pull_was_refused(exc: BaseException) -> bool:
    text = str(exc).lower()
    return any(
        word in text
        for word in (
            "unauthorized",
            "authentication",
            "denied",
            "pull access",
            "insufficient_scope",
        )
    )


def _ensure_local_image(client: docker.DockerClient, spec: SandboxSpec) -> None:  # type: ignore[name-defined]
    """Pull `spec.image` when the daemon does not have it yet.

    `registry_auth` is passed only to the pull. A private tag with no login
    fails before a container is created, and says to save the registry login
    on the runtime. A login whose host is not the image's registry is refused
    so the token is not sent anywhere else.
    """
    try:
        client.images.get(spec.image)
        return
    except docker.errors.ImageNotFound:
        pass
    auth = spec.registry_auth
    if auth is not None and auth.registry and auth.registry != registry_host_of(spec.image):
        raise SandboxError(
            f"registry login is for {auth.registry!r} but the image is on "
            f"{registry_host_of(spec.image)!r}"
        )
    repository, tag = _split_image_ref(spec.image)
    auth_config = None if auth is None else {"username": auth.username, "password": auth.password}
    try:
        client.images.pull(repository, tag=tag, auth_config=auth_config)
    except docker.errors.DockerException as exc:
        if auth is None and _pull_was_refused(exc):
            raise SandboxError(
                "image is missing and the registry refused an anonymous pull; "
                "add the registry login in the runtime setup"
            ) from exc
        raise SandboxError(f"image pull failed: {exc}") from exc


#: Blocking daemon calls run here, not on the default executor: a hung
#: daemon then strands at most these threads, and the event loop's own pool
#: (used by everything else in the process) stays free.
_DAEMON_POOL = concurrent.futures.ThreadPoolExecutor(
    max_workers=32, thread_name_prefix="oc8-docker"
)


async def _in_pool[T](fn: Callable[[], T]) -> T:
    """``fn()`` on the daemon pool, with the caller's context."""
    loop = asyncio.get_running_loop()
    ctx = contextvars.copy_context()
    return await loop.run_in_executor(_DAEMON_POOL, ctx.run, fn)


async def _bounded[T](fn: Callable[[], T], bound_s: float, what: str) -> T:
    """``fn()`` on the daemon pool, abandoned with ``SandboxError`` after
    ``bound_s`` seconds. The abandoned thread finishes or fails on its own."""
    try:
        return await asyncio.wait_for(_in_pool(fn), timeout=bound_s)
    except TimeoutError as exc:
        raise SandboxError(f"{what} did not return within {bound_s:.0f}s") from exc


#: How often ``wait`` looks for the command's exit marker.
_WAIT_POLL_S = 0.25
#: Longest one look may take (the marker read itself is killed after 2 s).
_POLL_CALL_TIMEOUT_S = 5.0
#: Extra time an exec with a ``timeout`` gets in Python, over the in-sandbox
#: ``timeout`` that kills its process.
_EXEC_GRACE_S = 5.0


def _configured_user(container: Container) -> str:
    """The user the sandbox runs as, from ITS CONFIGURATION (what ``spec.user``
    set at create time; empty means the image's own user, which is what
    Docker's exec then uses too). Never asked of the sandbox."""
    config = container.attrs.get("Config") or {}
    return str(config.get("User") or "")


#: After the exit marker appears, the daemon may not have copied the
#: command's last stdout bytes into its log yet (an exited container's log
#: is complete; a lingering one's lags by a few ms). ``wait`` returns once
#: the log has stopped growing, at most this long after the marker.
_LOG_SETTLE_MAX_S = 1.0
_LOG_SETTLE_STEP_S = 0.05


def _settle_logs(container: Container) -> None:
    """Return once the container's log has stopped growing for one step."""
    deadline = time.monotonic() + _LOG_SETTLE_MAX_S
    last = -1
    while time.monotonic() < deadline:
        try:
            size = len(container.logs(tail=50))
        except docker.errors.DockerException:
            return
        if size == last:
            return
        last = size
        time.sleep(_LOG_SETTLE_STEP_S)


def _read_exit(container: Container, user: str) -> int | None:
    """The command's exit code from the wrapper's marker, or None while it
    runs (or when the container stopped between the status check and here)."""
    try:
        code, output = container.exec_run(READ_EXIT_COMMAND, user=user)
    except docker.errors.APIError:
        return None
    if int(code) != 0:
        return None
    return parse_exit((output or b"").decode("utf-8", "replace"))


def _force_remove(container: Container) -> None:
    """Best-effort cleanup of a partially-provisioned container.

    Never lets a cleanup failure mask the original provisioning error.
    """
    try:
        container.remove(force=True, v=True)
    except docker.errors.DockerException:
        pass


def _writes(container: Container) -> set[str]:
    """The host folders a container has mounted writable. Both ways the daemon tells it: as
    it was asked for, and as it resolved it."""
    found = {
        mount["Source"]
        for mount in container.attrs.get("Mounts") or []
        if mount.get("Type") == "bind" and mount.get("RW")
    }
    for bind in (container.attrs.get("HostConfig") or {}).get("Binds") or []:
        source, _, mode = bind.split(":", 2) if bind.count(":") > 1 else (*bind.split(":"), "")
        if "ro" not in mode.split(","):
            found.add(source)
    return {path for path in found if path.startswith("/")}


def _gone(container: Container) -> bool:
    """Remove a container and say whether it is away. Somebody else may be at it too."""
    for _ in range(20):
        try:
            container.remove(force=True, v=True)
        except NotFound:
            return True
        except docker.errors.APIError as exc:
            if exc.response is None or exc.response.status_code != 409:
                return False
            time.sleep(0.5)
        else:
            return True
    return False


class DockerSandboxDriver:
    def __init__(self, client: docker.DockerClient | None = None) -> None:  # type: ignore[name-defined]
        self._client = client or SandboxDockerClient.from_env()
        if client is None and goes_over_ssh(self._client):
            logger.warning(
                "the container engine is reached over ssh: the output of a short command in a "
                "sandbox may come back incomplete. Use a unix socket or tcp with TLS instead."
            )
        # Whether this daemon can size a volume. None until the first sized
        # scratch dir asks; then remembered so later provisions do not pay a
        # refused create each.
        self._scratch_quota: bool | None = None

    def _remove_leftovers(self, run: str, folders: list[str]) -> None:
        """A run has one container at a time that writes its folder: one leg follows the
        other. If a worker died, that of the leg before may still run, and could change what
        is in `folders`, or what leads there. Everything else of the run stays: a sandbox
        without mounts, one that only reads, one that writes elsewhere."""
        # Deferred: oc8.sandbox.reaper imports this module.
        from oc8.sandbox.reaper import RUN_LABEL, _ours_namespace

        root = get_settings().runtime_session_root

        def place(path: str) -> str:
            # Below the session root by its words: a link in there may be the leftover's.
            inner = below(path, root)
            return os.path.realpath(path if inner is None else root) + f"/{inner or ''}"

        wanted = [place(folder).rstrip("/") + "/" for folder in folders]
        found = self._client.containers.list(
            filters={"label": ["oc8.sandbox=1", f"{RUN_LABEL}={run}"]}, ignore_removed=True
        )
        for container in found:
            written = [place(folder).rstrip("/") + "/" for folder in _writes(container)]
            if not _ours_namespace(container) or not any(
                one.startswith(other) or other.startswith(one)
                for one in written
                for other in wanted
            ):
                continue
            logger.warning("run %s: removing %s, left over from before", run, container.name)
            if not _gone(container):
                raise SandboxError("a container of an earlier leg still runs")

    async def remove_leftovers(self, run_id: str, folder: str) -> None:
        def _run() -> None:
            try:
                self._remove_leftovers(run_id, [folder])
            except docker.errors.DockerException as exc:
                raise SandboxError(f"could not look for an earlier container: {exc}") from exc

        await asyncio.to_thread(_run)

    def _start(self, spec: SandboxSpec, run_kwargs: dict[str, object]) -> Container:
        """Create and start the container.

        A spec with no scratch and no seed takes the one-call path it always
        took. Otherwise: create, unpack the archives into the CREATED
        container -- its filesystem and volumes exist, its process does not --
        and only then start. Scratch modes go in first, so a seed entry inside
        a scratch dir keeps its own mode.
        """
        if not spec.scratch and spec.seed is None:
            return self._client.containers.run(spec.image, detach=True, **run_kwargs)
        container = self._create(spec, run_kwargs)
        try:
            if spec.scratch and not container.put_archive("/", _scratch_modes(spec.scratch)):
                raise SandboxError("provision failed: scratch dirs were refused")
            if spec.seed is not None and not container.put_archive("/", spec.seed):
                raise SandboxError("provision failed: the seed was refused")
            container.start()
        except BaseException:
            _force_remove(container)
            raise
        return container

    def _create(self, spec: SandboxSpec, run_kwargs: dict[str, object]) -> Container:
        """Create (not start) the container, sizing scratch volumes if the
        daemon can and falling back to unsized ones if it cannot."""
        labels: Any = run_kwargs["labels"]
        if not spec.scratch:
            return self._client.containers.create(spec.image, **run_kwargs)
        if self._scratch_quota is not False:
            mounts = [_scratch_mount(s, sized=True, labels=labels) for s in spec.scratch]
            try:
                container = self._client.containers.create(spec.image, mounts=mounts, **run_kwargs)
            except docker.errors.APIError as exc:
                if not _quota_refused(exc):
                    raise
                self._scratch_quota = False
            else:
                self._scratch_quota = True
                return container
        mounts = [_scratch_mount(s, sized=False, labels=labels) for s in spec.scratch]
        return self._client.containers.create(spec.image, mounts=mounts, **run_kwargs)

    async def provision(self, spec: SandboxSpec) -> SandboxHandle:
        """Create the container, unpack scratch modes and the seed, then start.

        The order (see ``_start``) is the guarantee: nothing in ``spec.seed`` can be missing
        when the command's first instruction runs, because the process does
        not exist until every archive is in. ``spec.egress`` is accepted and
        ignored -- Docker has no allowlist to apply, so the network settings
        stay exactly what ``network_disabled``/``network`` say.
        """

        validate_scratch(spec)

        def _run() -> SandboxHandle:
            run_kwargs: dict[str, object] = dict(
                # The sandbox outlives its command (see oc8.sandbox.linger):
                # `wait` reads the exit code from /.oc8/exit, and output and
                # state stay readable through exec after the command is done.
                command=lingering_command(list(spec.command)),
                # Small, writable by any uid, and fine on a read-only root.
                tmpfs={MARKER_DIR: "rw,size=64k,mode=1777"},
                environment=dict(spec.env),
                working_dir=spec.workdir,
                labels=_labels(spec.labels, max_lifetime_s=spec.max_lifetime_s),
                tty=False,
                mem_limit=spec.mem_limit,
                pids_limit=spec.pids_limit,
                nano_cpus=int(spec.cpu_limit * 1_000_000_000),
                network_disabled=spec.network_disabled,
                cap_drop=spec.cap_drop,
                security_opt=["no-new-privileges"],
                privileged=False,
            )
            if spec.network is not None and not spec.network_disabled:
                run_kwargs["network"] = spec.network
            if spec.runtime is not None:
                run_kwargs["runtime"] = spec.runtime
            if spec.read_only:
                run_kwargs["read_only"] = True
            if spec.user is not None:
                run_kwargs["user"] = spec.user
            if spec.name is not None:
                run_kwargs["name"] = spec.name
            try:
                _ensure_local_image(self._client, spec)
            except docker.errors.DockerException as exc:
                raise SandboxError(f"provision failed: {exc}") from exc
            if spec.mounts:
                # Deferred: oc8.sandbox.reaper imports this module.
                from oc8.sandbox.reaper import RUN_LABEL

                run = spec.labels.get(RUN_LABEL)
                try:
                    if run:
                        self._remove_leftovers(run, [m.host_path for m in spec.mounts])
                except docker.errors.DockerException as exc:
                    raise SandboxError(f"provision failed: {exc}") from exc
                # Only now: nothing is left that could swap a folder after the look.
                require_real(spec.mounts, session_root=get_settings().runtime_session_root)
                # Deliberately unvalidated here: the driver has no idea what root is
                # legitimate for a given caller beyond that. `sandbox.mounts.validate_mounts`
                # is the gate, and every caller must pass through it.
                run_kwargs["volumes"] = {
                    m.host_path: {"bind": m.container_path, "mode": "ro" if m.readonly else "rw"}
                    for m in spec.mounts
                }
            try:
                container = self._start(spec, run_kwargs)
            except docker.errors.DockerException as exc:
                raise SandboxError(f"provision failed: {exc}") from exc

            # `working_dir` above already makes Docker create the directory, so
            # this exec only has to cover the case a mount shadowed it. It runs
            # ONLY while the container is still up, because a one-shot image --
            # the provisioner is one -- can finish its whole job before this
            # line is reached. Exec-ing into an exited container then fails with
            # 126 or a 409, and provisioning reported a failure for a container
            # that had already succeeded. Measured 2026-08-02: one run in three
            # of `test_the_session_dbs_use_the_journal_mode_the_harness_requires`
            # died that way IN ISOLATION, which is also part of what this repo
            # has been recording as "nanoclaw is flaky in full runs".
            container.reload()
            if container.status == "running":
                try:
                    res = container.exec_run(["mkdir", "-p", spec.workdir])
                except docker.errors.APIError as exc:
                    # 409 is "container is not running" -- it exited between the
                    # reload and here. Same benign case as the branch above.
                    if exc.response is not None and exc.response.status_code == 409:
                        return SandboxHandle(container_id=container.id, image=spec.image)
                    _force_remove(container)
                    raise SandboxError(f"provision failed: {exc}") from exc
                except docker.errors.DockerException as exc:
                    _force_remove(container)
                    raise SandboxError(f"provision failed: {exc}") from exc
                if res.exit_code != 0:
                    # The docstring above already names this exact race's OTHER
                    # shape: the container can exit between `reload()` and here,
                    # and when it does the daemon does not always raise (the 409
                    # branch above) -- sometimes the exec API call itself
                    # succeeds, but the process it describes never truly started
                    # in a container whose namespace was already tearing down, so
                    # it comes back with a nonzero code that LOOKS like a real
                    # command failure (measured: 126) but is not one. A fresh
                    # status check is what tells the two apart: a container that
                    # is no longer running by the time we ask again cannot be
                    # trusted to have "genuinely" failed a command, so treat that
                    # the same as the 409 case. Only a container that is STILL
                    # running gets treated as a real failure.
                    container.reload()
                    if container.status != "running":
                        return SandboxHandle(container_id=container.id, image=spec.image)
                    _force_remove(container)
                    raise SandboxError(
                        f"provision failed: mkdir -p {spec.workdir} exited {res.exit_code}"
                    )
            return SandboxHandle(container_id=container.id, image=spec.image)

        return await _in_pool(_run)

    async def wait(self, handle: SandboxHandle, timeout_s: float = 600.0) -> int:
        """Block until the sandbox's COMMAND exits, for at most timeout_s;
        return its exit code.

        The container itself lingers after the command (see
        oc8.sandbox.linger), so completion is the exit code the wrapper
        writes to /.oc8/exit, read through exec as the sandbox user. A
        container that stopped anyway (killed, out of memory, an image whose
        entrypoint ignores the command) reports its own exit code, as
        before. Reaching timeout_s RAISES ``TimeoutError``; -1 is returned
        for docker-level faults (container gone, daemon error).
        """

        deadline = time.monotonic() + timeout_s

        def _poll() -> int | None:
            """One look: the command's exit code, or None while it runs."""
            container = self._client.containers.get(handle.container_id)
            container.reload()
            if container.status not in ("running", "created", "restarting"):
                state = container.attrs.get("State") or {}
                return int(state.get("ExitCode", -1))
            code = _read_exit(container, _configured_user(container))
            if code is not None:
                _settle_logs(container)
            return code

        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError(f"sandbox command still running after {timeout_s:.0f}s")
            try:
                # Bounded here too: a daemon call that never answers (an exec
                # into a dying container) must not outlive the deadline. A
                # thread abandoned this way finishes or fails on its own.
                code = await asyncio.wait_for(
                    _in_pool(_poll), timeout=min(_POLL_CALL_TIMEOUT_S, left)
                )
            except TimeoutError:
                code = None
            except docker.errors.DockerException:
                return -1
            if code is not None:
                return code
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError(f"sandbox command still running after {timeout_s:.0f}s")
            await asyncio.sleep(min(_WAIT_POLL_S, left))

    async def logs(self, handle: SandboxHandle) -> str:
        def _run() -> str:
            try:
                container = self._client.containers.get(handle.container_id)
                # Trailing window, not a hard cap on what a runtime plugin
                # CAN emit: claude_code_runtime already documents dropping
                # --include-partial-messages specifically to keep its own
                # output under the old 4000-char version of this, and
                # opencode_runtime has no equivalent lever to drop (its
                # verbosity comes from the MCP tool schema list itself, not
                # an optional flag) -- so a wide tool grant (github+jira+
                # hubspot together, ~80 tools) reliably pushed the terminal
                # event out before this cap could catch it. Bumped 20x rather
                # than removed: still a deliberate bound against one runaway
                # container's log flooding memory/DB, just sized for a
                # tool-schema-heavy session instead of a minimal one.
                out: str = container.logs().decode("utf-8", "replace")[-80_000:]
                return out
            except docker.errors.DockerException:
                return ""

        return await _in_pool(_run)

    async def teardown(self, handle: SandboxHandle) -> None:
        def _run() -> None:
            try:
                # v=True: scratch dirs are anonymous volumes and go with it.
                self._client.containers.get(handle.container_id).remove(force=True, v=True)
            except NotFound:
                return
            except docker.errors.DockerException as exc:
                raise SandboxError(f"teardown failed: {exc}") from exc

        await _in_pool(_run)

    async def exec(
        self,
        handle: SandboxHandle,
        command: list[str],
        *,
        workdir: str | None = None,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> ExecResult:
        """Run ``command`` in the sandbox container.

        Runs as the container's configured user (Docker's exec default).
        When ``timeout`` is given, the call is also bounded in Python (plus
        a few seconds), raising ``SandboxError``, and the command is wrapped
        with the container's own ``timeout`` utility (busybox on alpine; verified to
        accept ``-s KILL``) so the *running process* is SIGKILLed on expiry —
        not just abandoned on the Python side. This frees the
        ``asyncio.to_thread`` worker even if the process itself ignores
        SIGTERM, closing the DoS gap where a hung command could hold a
        worker thread forever. A timed-out command yields a non-zero exit
        code (137 for SIGKILL). Callers that want a standing default should
        pass ``timeout=DEFAULT_EXEC_TIMEOUT``; ``exec`` itself defaults to
        ``None`` (no timeout) to keep existing callers unchanged.
        """
        if timeout is not None:
            command = ["timeout", "-s", "KILL", str(int(timeout)), *command]

        def _run() -> ExecResult:
            try:
                container = self._client.containers.get(handle.container_id)
                code, output = container.exec_run(command, workdir=workdir)
            except docker.errors.DockerException as exc:
                raise SandboxError(f"exec failed: {exc}") from exc
            text = output.decode("utf-8", errors="replace") if output else ""
            return ExecResult(exit_code=int(code), output=text)

        # Bounded in Python as well, always: the in-sandbox `timeout` cannot
        # help when the daemon call itself never returns (an exec into a
        # sandbox that is being torn down). Without a timeout, the setting's
        # default bounds it.
        bound = (
            timeout + _EXEC_GRACE_S
            if timeout is not None
            else get_settings().sandbox_exec_default_timeout_s
        )
        return await _bounded(_run, bound, "exec")

    async def fs_write(self, handle: SandboxHandle, path: str, content: bytes) -> None:
        directory = posixpath.dirname(path) or "/"
        name = posixpath.basename(path)

        def _run() -> None:
            try:
                container = self._client.containers.get(handle.container_id)
                container.exec_run(["mkdir", "-p", directory])
                buf = io.BytesIO()
                with tarfile.open(fileobj=buf, mode="w") as tar:
                    info = tarfile.TarInfo(name=name)
                    info.size = len(content)
                    tar.addfile(info, io.BytesIO(content))
                if not container.put_archive(directory, buf.getvalue()):
                    raise SandboxError(f"put_archive rejected write to {path}")
            except docker.errors.DockerException as exc:
                raise SandboxError(f"fs_write failed: {exc}") from exc

        await _in_pool(_run)

    async def fs_read(self, handle: SandboxHandle, path: str) -> bytes:
        def _run() -> bytes:
            try:
                container = self._client.containers.get(handle.container_id)
                code, output = container.exec_run(["cat", path], demux=True)
            except docker.errors.DockerException as exc:
                raise SandboxError(f"fs_read failed: {exc}") from exc
            if int(code) != 0:
                raise SandboxError(f"fs_read: {path} not readable (exit {code})")
            stdout, _stderr = output
            return stdout or b""

        return await _in_pool(_run)

    async def put_archive(self, handle: SandboxHandle, path: str, data: bytes) -> None:
        def _run() -> None:
            try:
                container = self._client.containers.get(handle.container_id)
                try:
                    accepted = container.put_archive(path, data)
                except NotFound:
                    # The container exists (`get` above found it), so it is the
                    # target directory that is missing. Creating it needs a
                    # running process, same as `fs_write`.
                    container.reload()
                    if container.status != "running":
                        raise SandboxError(f"put_archive: {path} does not exist") from None
                    code, _ = container.exec_run(["mkdir", "-p", path])
                    if int(code) != 0:
                        raise SandboxError(f"put_archive: cannot create {path}") from None
                    accepted = container.put_archive(path, data)
                if not accepted:
                    raise SandboxError(f"put_archive rejected the archive for {path}")
            except docker.errors.DockerException as exc:
                raise SandboxError(f"put_archive failed: {exc}") from exc

        await _in_pool(_run)

    async def get_archive(
        self, handle: SandboxHandle, path: str, *, max_bytes: int | None = None
    ) -> bytes:
        """``tar -c`` of ``path``, run through exec AS THE SANDBOX USER.

        The user comes from the container's own configuration (``Config.User``,
        set from ``spec.user`` at create time), never from the sandbox, so the
        read reaches exactly what the sandbox's own processes can: a link or a
        swapped directory pointing at a file only root can read yields
        nothing. Docker's archive API is not used for reads: the daemon reads
        as root. Needs a running container, which a lingering sandbox is
        after its command exits; stdout is capped while it streams.
        """
        cap = _archive_cap(max_bytes)

        def _run() -> bytes:
            try:
                container = self._client.containers.get(handle.container_id)
                user = _configured_user(container)
                api = self._client.api
                exec_id = api.exec_create(
                    container.id,
                    archive_command(path),
                    stdout=True,
                    stderr=True,
                    user=user,
                )["Id"]
                stream = api.exec_start(exec_id, stream=True, demux=True)
            except NotFound as exc:
                raise SandboxError(f"get_archive: {handle.container_id} does not exist") from exc
            except docker.errors.DockerException as exc:
                raise SandboxError(f"get_archive failed: {exc}") from exc
            stderr = bytearray()

            def _stdout() -> Iterator[bytes]:
                for out, err in stream:
                    if err and len(stderr) < 4096:
                        stderr.extend(err[: 4096 - len(stderr)])
                    if out:
                        yield out

            with _spool_capped(_stdout(), cap) as spool:
                try:
                    code = int(api.exec_inspect(exec_id).get("ExitCode") or 0)
                except docker.errors.DockerException as exc:
                    raise SandboxError(f"get_archive failed: {exc}") from exc
                if not tar_succeeded(code):
                    raise archive_error(path, code, stderr.decode("utf-8", "replace"))
                return relative_archive(spool)

        return await _bounded(_run, get_settings().sandbox_archive_timeout_s, "get_archive")

    async def reap_orphans(self) -> int:
        """The fixed, no-argument orphan sweep the runtime-provisioner API
        exposes at ``POST /v1/reap-orphans`` (see
        ``oc8.runtime_provisioner.app``): remove containers whose run has
        finished. Deliberately just the count, not the container names --
        the provisioner boundary never lets a Docker identifier cross it.
        `oc8.sandbox.reaper.reap_orphaned_containers` is the richer,
        name-returning function the worker's own startup sweep calls
        in-process; this wraps it so `ProvisionerSandboxDriver.reap_orphans`
        has the same fixed operation to call over HTTP as it does today
        in-process.
        """
        # Deferred import: oc8.sandbox.reaper imports NAMESPACE_LABEL from
        # this module, so a module-level import here would be circular.
        from oc8.sandbox.reaper import reap_orphaned_containers

        removed = await reap_orphaned_containers(client=self._client)
        return len(removed)
