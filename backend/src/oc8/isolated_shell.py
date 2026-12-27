"""The thin agent shell that runs INSIDE an isolated per-run container (§8.3).

It holds no secrets and no data — only a run-scoped token and the control-plane
internal URL, both from the environment. It drives the run by alternating
`step` (a model turn) and `tools` (batch-execute tool calls) over the internal
API, then reports the terminal result. All privileged work happens
control-plane-side.

Deliberately depends only on the standard library + httpx, never on oc8 core, so
the container is a genuinely thin execution shell.
"""

from __future__ import annotations

import base64
import binascii
import errno
import json
import os
import re
import stat
import subprocess
import sys
from collections.abc import Callable
from typing import Any

import httpx

#: Hard backstop only -- the control plane (internal_agent.py's /step) enforces
#: the real, per-agent step budget (agent.engine._max_steps) and ends the run
#: with status_override="done" well before this fires in normal operation.
#: Set high enough that a generous per-agent override (config.py's
#: agent_max_steps default is 200) never gets silently truncated here.
MAX_ITERS = 2000
MAX_BODY_CHARS = 1000
#: How long a single run_shell command may run before this shell reports a
#: timeout instead of waiting forever -- there is no outer backstop for a
#: local subprocess the way there is for a model call (the container-level
#: `agent_max_steps * 60s` wait only bounds the WHOLE run, not one command).
RUN_SHELL_TIMEOUT_S = 120.0
#: Truncation cap for run_shell's stdout/stderr -- larger than MAX_BODY_CHARS
#: (that one is for a log line; this is real tool output the model reads).
RUN_SHELL_OUTPUT_CHARS = 4000


def program_timeout_s(raw: str | None) -> float:
    """How long a single run_program may run. Default 120; clamp 1..600.

    Callers pass `os.environ.get("OC8_RUN_PROGRAM_TIMEOUT_S")` the same way
    `_run_shell_locally` reads the `RUN_SHELL_TIMEOUT_S` module constant at
    the subprocess call site.
    """
    if raw is None:
        return 120.0
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 120.0
    return max(1.0, min(600.0, value))


#: A name the log may hold: on one line, and nothing a terminal acts on.
_LOGGABLE = re.compile(r"[\w.-]{1,128}")
MAX_LOGGED_NAMES = 20


def _tool_for_log(name: object, declared: dict[str, Any]) -> str:
    """The name of a tool the run was offered (`declared` of /step). Any other is the
    model's own words, and may hold a customer's data or a line break."""
    known = isinstance(name, str) and name in declared and _LOGGABLE.fullmatch(name)
    return str(name) if known else "an unknown tool"


def _arguments_for_log(name: object, arguments: object, declared: dict[str, Any]) -> str:
    """The names of a call's arguments that its tool declares, and how many others there
    are. Never a value: the log leaves the container."""
    if not isinstance(arguments, dict) or not arguments:
        return "no named arguments"
    fields = declared.get(name) if isinstance(name, str) else None
    known = sorted(
        key
        for key in (fields if isinstance(fields, list) else ())
        if isinstance(key, str) and key in arguments and _LOGGABLE.fullmatch(key)
    )
    said = ", ".join(known[:MAX_LOGGED_NAMES])
    if len(known) > MAX_LOGGED_NAMES:
        said += f", +{len(known) - MAX_LOGGED_NAMES} more"
    unknown = len(arguments) - len(known)
    if not unknown:
        return said
    return f"{said}, +{unknown} unknown" if said else f"{unknown} unknown"


def _why(exc: Exception, path: str) -> str:
    """The reason in `exc` for the log, without the file's name."""
    text = str(exc)
    for name in (path, path.rpartition("/")[2]):
        if name:
            text = text.replace(repr(name), "it").replace(name, "it")
    return text


def check_response(resp: httpx.Response) -> None:
    """`raise_for_status()`, but the message carries the control plane's reason.

    When the shell dies the only trace left is the container log tail, so a bare
    "Client error '402 Payment Required'" means the cause is simply gone -- while
    the body says which budget, which frame, which tool. Deliberately duplicated
    from `modelrouter.http_errors` rather than imported: this module must depend
    on nothing but the standard library and httpx (see the module docstring).
    """
    if not resp.is_error:
        return
    try:
        body = resp.text[:MAX_BODY_CHARS]
    except Exception:
        body = ""
    message = f"{resp.status_code} from {resp.request.url}"
    if body:
        message = f"{message}: {body}"
    raise httpx.HTTPStatusError(message, request=resp.request, response=resp)


def _decode_captured(v: str | bytes | None) -> str:
    if isinstance(v, bytes):
        return v.decode(errors="replace")
    return v if isinstance(v, str) else ""


def _run_shell_locally(command: str, *, cwd: str = "/workspace") -> dict[str, Any]:
    """Runs `command` in THIS process via subprocess -- the one tool call
    this shell executes itself instead of proxying to the backend (see the
    module docstring). `cwd` defaults to /workspace, the same directory the
    existing write_output_file/sync_run_output mechanism already watches."""
    try:
        proc = subprocess.run(
            command,
            shell=True,
            cwd=cwd,
            timeout=RUN_SHELL_TIMEOUT_S,
            capture_output=True,
            text=True,
        )
        return {
            "stdout": proc.stdout[:RUN_SHELL_OUTPUT_CHARS],
            "stderr": proc.stderr[:RUN_SHELL_OUTPUT_CHARS],
            "exit_code": proc.returncode,
            "timed_out": False,
        }
    except subprocess.TimeoutExpired as exc:
        stdout = _decode_captured(exc.stdout)
        stderr = _decode_captured(exc.stderr)
        return {
            "stdout": stdout[:RUN_SHELL_OUTPUT_CHARS],
            "stderr": stderr[:RUN_SHELL_OUTPUT_CHARS],
            "exit_code": None,
            "timed_out": True,
        }


def _run_program_locally(
    code: str,
    *,
    step_no: int,
    cwd: str = "/workspace",
    timeout_s: float | None = None,
) -> dict[str, Any]:
    """Writes `code` to programs/step-{n}.py and runs it with python3.

    Same local_result shape as `_run_shell_locally`. Timeout comes from
    `OC8_RUN_PROGRAM_TIMEOUT_S` (via `program_timeout_s`) unless overridden.
    """
    programs_dir = os.path.join(cwd, "programs")
    os.makedirs(programs_dir, exist_ok=True)
    path = os.path.join(programs_dir, f"step-{step_no}.py")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(code)
    timeout = (
        timeout_s
        if timeout_s is not None
        else program_timeout_s(os.environ.get("OC8_RUN_PROGRAM_TIMEOUT_S"))
    )
    # Scripts live under programs/, so python3 puts that dir on sys.path[0]
    # — not cwd. Without PYTHONPATH=cwd, `import oc8_tools` fails even when
    # /workspace/oc8_tools.py exists (P12 bulk_partner_review).
    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = cwd if not existing else f"{cwd}{os.pathsep}{existing}"
    try:
        proc = subprocess.run(
            ["python3", path],
            cwd=cwd,
            timeout=timeout,
            capture_output=True,
            text=True,
            env=env,
        )
        return {
            "stdout": proc.stdout[:RUN_SHELL_OUTPUT_CHARS],
            "stderr": proc.stderr[:RUN_SHELL_OUTPUT_CHARS],
            "exit_code": proc.returncode,
            "timed_out": False,
        }
    except subprocess.TimeoutExpired as exc:
        stdout = _decode_captured(exc.stdout)
        stderr = _decode_captured(exc.stderr)
        return {
            "stdout": stdout[:RUN_SHELL_OUTPUT_CHARS],
            "stderr": stderr[:RUN_SHELL_OUTPUT_CHARS],
            "exit_code": None,
            "timed_out": True,
        }


def _mirror_spill(spill: dict[str, Any] | None, *, root: str) -> None:
    if not spill:
        return
    filename = str(spill.get("filename") or "").strip()
    if not filename or "/" in filename or filename in {".", ".."}:
        return
    dest_dir = os.path.join(root, "tool-results")
    os.makedirs(dest_dir, exist_ok=True)
    with open(os.path.join(dest_dir, filename), "w", encoding="utf-8") as fh:
        fh.write(str(spill.get("content") or ""))


#: Where a file a tool fetched is written, as the control plane names it.
#: Mirrors `oc8.runtime.input_files.INPUT_PATH` (this module imports nothing
#: of oc8's, see the module docstring).
INPUT_PATH = "/workspace/input/"
#: The most names of the input directory sent with one /tools request.
MAX_INPUT_NAMES = 10_000


class InputFileRefused(Exception):
    """A file the control plane sent that this shell will not write."""


def _input_listing(root: str) -> list[str]:
    """The names in `root`/input (none when it is not a plain directory):
    sent with every /tools request, so a file the control plane names for
    it never takes the name of one already there."""
    path = os.path.join(root, "input")
    if os.path.islink(path) or not os.path.isdir(path):
        return []
    try:
        return sorted(os.listdir(path))[:MAX_INPUT_NAMES]
    except OSError:
        return []


def _input_name(path: str) -> str:
    """The one file name `path` gives directly under the input directory."""
    if not path.startswith(INPUT_PATH):
        raise InputFileRefused(f"{path!r} is not under {INPUT_PATH}")
    name = path[len(INPUT_PATH) :]
    if not name or name in {".", ".."} or any(sep in name for sep in ("/", "\\", "\x00")):
        raise InputFileRefused(f"{path!r} does not name a file directly in {INPUT_PATH}")
    return name


def write_input_file(entry: dict[str, Any], *, root: str) -> str:
    """Write one file a tool result carried into `root`/input; its path.

    Only a single name directly under the input directory is taken; the
    directory must not be a symlink, and is opened without following one.
    The bytes go to a temporary file first and are linked into place, which
    fails rather than replacing anything already there -- a file there is
    never overwritten, a symlink never followed, and a reader never sees a
    half-written file."""
    name = _input_name(str(entry.get("path") or ""))
    try:
        data = base64.b64decode(str(entry.get("content_b64") or ""), validate=True)
    except (binascii.Error, ValueError):
        raise InputFileRefused(f"the content for {name!r} is not base64") from None
    size = entry.get("size")
    if isinstance(size, int) and size != len(data):
        raise InputFileRefused(f"{name!r} is {len(data)} bytes, not the {size} announced")
    input_dir = os.path.join(root, "input")
    if os.path.islink(input_dir):
        raise InputFileRefused(f"{INPUT_PATH} is a symlink")
    os.makedirs(input_dir, exist_ok=True)
    if os.path.realpath(input_dir) != os.path.join(os.path.realpath(root), "input"):
        raise InputFileRefused(f"{INPUT_PATH} leads outside the workspace")
    try:
        dir_fd = os.open(input_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise InputFileRefused(f"{INPUT_PATH} cannot be opened: {exc}") from None
    try:
        tmp = f".oc8-incoming-{os.getpid()}-{os.urandom(6).hex()}"
        fd = os.open(
            tmp,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o644,
            dir_fd=dir_fd,
        )
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            _place(tmp, name, dir_fd=dir_fd)
        finally:
            try:
                os.unlink(tmp, dir_fd=dir_fd)
            except FileNotFoundError:
                pass
    finally:
        os.close(dir_fd)
    return os.path.join(input_dir, name)


#: `link` errors that mean the filesystem has no hard links, not a conflict.
_NO_HARD_LINKS = frozenset(
    {errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EXDEV, errno.ENOSYS}
)


def _place(tmp: str, name: str, *, dir_fd: int) -> None:
    """Move the written `tmp` to `name`, never replacing anything there.

    A hard link fails atomically when `name` exists. Where the filesystem has
    none, a rename after an existence check (`lstat`, so a symlink counts as
    there): the check and the rename are not one step, but nothing else
    writes into the input directory while the shell does."""
    taken = f"{INPUT_PATH}{name} already exists; it is left as it is"
    try:
        os.link(tmp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        return
    except FileExistsError:
        raise InputFileRefused(taken) from None
    except OSError as exc:
        if exc.errno not in _NO_HARD_LINKS:
            raise
    try:
        os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        os.rename(tmp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        return
    raise InputFileRefused(taken)


def _write_input_files(files: object, *, root: str, log: Any) -> None:
    """Every file of one result, each on its own: one refused or failing
    file is logged and leaves the others written."""
    for entry in files if isinstance(files, list) else []:
        path = str(entry.get("path") if isinstance(entry, dict) else "")
        try:
            if not isinstance(entry, dict):
                raise InputFileRefused("not a file entry")
            write_input_file(entry, root=root)
        except InputFileRefused as exc:
            log(f"refused to write a file: {_why(exc, path)}")
        except OSError as exc:
            log(f"could not write a file: {_why(exc, path)}")
        else:
            log(f"wrote a file ({entry.get('size')} bytes, file id {entry.get('file_id')})")


#: Where a file argument names a workspace file, as the model writes it.
#: Mirrors `oc8.agent.run_files.WORKSPACE_PATH`.
WORKSPACE_PATH = "/workspace/"
#: The most bytes a workspace file handed over may have: the control plane's
#: cap for every run file (`MAX_ATTACHMENT_BYTES`). A larger file is refused
#: here, before it is read.
MAX_WORKSPACE_FILE_BYTES = 25 * 1024 * 1024


class WorkspaceFileRefused(Exception):
    """A file argument's workspace path this shell will not hand over."""


def read_workspace_file(
    path: str, *, root: str, max_bytes: int | None = None, what: str = "a file"
) -> bytes:
    """The bytes of the plain file `path` (`/workspace/...`) names under `root`.

    The path must stay inside the workspace once every symlink and `..` is
    resolved, and name a regular file no larger than `max_bytes` (the
    run-file cap unless the caller asks for less). The size is checked
    before a byte is read, and never more than `max_bytes + 1` are read."""
    if max_bytes is None:
        max_bytes = MAX_WORKSPACE_FILE_BYTES
    if not path.startswith(WORKSPACE_PATH) or "\x00" in path:
        raise WorkspaceFileRefused(f"{path!r} is not under {WORKSPACE_PATH}")
    workspace = os.path.realpath(root)
    real = os.path.realpath(os.path.join(workspace, path[len(WORKSPACE_PATH) :]))
    if os.path.commonpath([workspace, real]) != workspace or real == workspace:
        raise WorkspaceFileRefused(f"{path!r} leads outside the workspace")
    try:
        fd = os.open(real, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        raise WorkspaceFileRefused(f"{path!r} cannot be opened: {exc.strerror}") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise WorkspaceFileRefused(f"{path!r} is not a plain file")
        if info.st_size > max_bytes:
            raise WorkspaceFileRefused(
                f"{path!r} is {info.st_size} bytes; {what} can be handed over up to "
                f"{max_bytes // (1024 * 1024)} MB"
            )
    except BaseException:
        os.close(fd)
        raise
    with os.fdopen(fd, "rb") as fh:
        data = fh.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise WorkspaceFileRefused(f"{path!r} grew past the cap while it was read")
    return data


#: view_images: the most paths one call may name, and the most bytes one image
#: may have. Mirrors `oc8.agent.view_images` (the control plane checks again).
VIEW_IMAGES_MAX_PATHS = 4
VIEW_IMAGE_MAX_BYTES = 2 * 1024 * 1024


def sniff_image(data: bytes) -> str | None:
    """The content type the bytes are (PNG, JPEG or WebP), or None.
    Mirrors `oc8.agent.view_images.sniff_image`."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _view_images_locally(arguments: Any, *, root: str) -> dict[str, Any]:
    """view_images' `local_result`: each requested workspace image's bytes,
    and why any other could not be read. Only /workspace paths, through
    `read_workspace_file`; only PNG, JPEG or WebP by their bytes, never by
    their name; at most `VIEW_IMAGE_MAX_BYTES` each, `VIEW_IMAGES_MAX_PATHS`
    per call."""
    images: list[dict[str, str]] = []
    errors: list[dict[str, str]] = []
    paths = arguments.get("paths") if isinstance(arguments, dict) else None
    if not isinstance(paths, list) or not paths or not all(isinstance(p, str) for p in paths):
        reason = f"paths must be a list of 1 to {VIEW_IMAGES_MAX_PATHS} /workspace/... paths"
        return {"images": images, "errors": [{"path": "", "reason": reason}]}
    if len(paths) > VIEW_IMAGES_MAX_PATHS:
        reason = f"at most {VIEW_IMAGES_MAX_PATHS} images per call; {len(paths)} were given"
        return {"images": images, "errors": [{"path": "", "reason": reason}]}
    for path in dict.fromkeys(paths):
        try:
            # The size is checked from the file's stat before it is read: an
            # oversized image is never loaded into memory.
            data = read_workspace_file(
                path, root=root, max_bytes=VIEW_IMAGE_MAX_BYTES, what="an image"
            )
        except WorkspaceFileRefused as exc:
            errors.append({"path": path, "reason": str(exc)})
            continue
        content_type = sniff_image(data)
        if content_type is None:
            errors.append({"path": path, "reason": "not a PNG, JPEG or WebP image"})
            continue
        images.append(
            {
                "path": path,
                "content_type": content_type,
                "data_b64": base64.b64encode(data).decode(),
            }
        )
    return {"images": images, "errors": errors}


def _file_slots(node: Any, path: list[Any]) -> list[tuple[Any, Any]]:
    """`(container, key)` of every value `path` reaches in `node` (a property
    name, "*" for every item of an array, an index, or `{"other_than": [...]}`
    for every value of an object but those names)."""
    if not path:
        return []
    head, rest = path[0], path[1:]
    keys: list[Any]
    if isinstance(head, dict):
        declared = head.get("other_than")
        keys = (
            [key for key in node if key not in declared]
            if isinstance(node, dict) and isinstance(declared, list)
            else []
        )
    elif head == "*":
        keys = list(range(len(node))) if isinstance(node, list) else []
    elif isinstance(head, int) and not isinstance(head, bool):
        keys = [head] if isinstance(node, list) and 0 <= head < len(node) else []
    elif isinstance(head, str):
        keys = [head] if isinstance(node, dict) and head in node else []
    else:
        keys = []
    if not rest:
        return [(node, key) for key in keys]
    return [slot for key in keys for slot in _file_slots(node[key], rest)]


def rewrite_file_arguments(
    call: dict[str, Any], *, upload: Callable[[str], str], log: Callable[[str], None]
) -> Any:
    """`call`'s arguments with every workspace path in a file argument (the
    `file_arguments` /step names for its tool) replaced by the id `upload`
    returns for it -- so the call, and an approval held on it, name those
    exact bytes, never a path whose file may change. A path that cannot be
    handed over is logged and left as it is: the control plane then refuses
    the call as naming no file of the run."""
    arguments = call.get("arguments", {})
    paths = call.get("file_arguments")
    if not isinstance(arguments, dict) or not isinstance(paths, list) or not paths:
        # Passed on as the model wrote them, whatever they are: the control
        # plane decides what to make of them.
        return arguments
    rewritten: dict[str, Any] = json.loads(json.dumps(arguments))
    handed: dict[str, str] = {}
    for path in paths:
        if not isinstance(path, list):
            continue
        for container, key in _file_slots(rewritten, path):
            value = container[key]
            if not isinstance(value, str) or not value.startswith(WORKSPACE_PATH):
                continue
            if value not in handed:
                try:
                    handed[value] = upload(value)
                except WorkspaceFileRefused as exc:
                    log(f"did not hand over a file: {_why(exc, value)}")
                    continue
                except (httpx.HTTPError, ValueError) as exc:
                    # Refused, unreachable, or an answer that is not a file id:
                    # the path stays, and the control plane refuses the call.
                    log(f"could not hand over a file: {_why(exc, value)}")
                    continue
                log(f"handed over a file as file id {handed[value]}")
            container[key] = handed[value]
    return rewritten


def main() -> int:
    base = os.environ["OC8_INTERNAL_URL"].rstrip("/")
    token = os.environ["OC8_AGENT_TOKEN"]
    run_id = os.environ["OC8_RUN_ID"]
    workspace = os.environ.get("OC8_WORKSPACE", "/workspace")
    headers = {"Authorization": f"Bearer {token}"}
    api = f"{base}/api/v1/internal/agent/{run_id}"

    # Before this, the ONLY output this process ever produced was one line on
    # suspend and one on finish -- an operator running `docker logs` on a run
    # that was still in progress, or one that got force-killed by the
    # provisioner's timeout teardown, saw nothing at all. Every line below is
    # printed to stderr with an explicit flush: this process can be SIGKILLed
    # (isolated.py's teardown removes the container in its `finally`, whether
    # this run finished cleanly or the outer wait() timed out on a wedged
    # container), and a line still sitting in a stdio buffer at that moment is
    # gone for good.
    def log(message: str) -> None:
        print(f"[shell] run {run_id}: {message}", file=sys.stderr, flush=True)

    log("starting")
    status, output = "done", ""
    step_no = 0
    try:
        # 120s used to be too tight for a reasoning-heavy model (e.g.
        # z-ai/glm-5.3-flash via OpenRouter): a single /step completion can
        # legitimately take several minutes, and a client-side ReadTimeout
        # here crashes the whole run with no useful message -- not the
        # graceful "waiting_for_approval"/"waiting_for_input" suspend this
        # loop already handles below. The outer provisioner wait() timeout
        # (agent_max_steps * 60s, config.py) stays the real backstop.
        with httpx.Client(timeout=300.0, headers=headers) as c:
            for step_no in range(1, MAX_ITERS + 1):
                r = c.post(f"{api}/step", json={"workspace_input": _input_listing(workspace)})
                check_response(r)
                step = r.json()
                # A held call this step finished may have fetched a file:
                # written before anything the model asks for next runs.
                _write_input_files(step.get("files"), root=workspace, log=log)
                output = step.get("text") or output
                calls = step.get("tool_calls") or []
                # Absent (an older backend): the log names no tool.
                declared = step.get("declared")
                declared = declared if isinstance(declared, dict) else {}
                # The control plane's go-ahead for running a local tool at all.
                # A command runs here BEFORE /tools decides on it, so /tools'
                # DENY would come too late. Absent (an older backend) means
                # none: fail closed.
                local_allowed = set(step.get("local_allowed") or ())
                # Per call, where the backend sends it: one approval of two
                # identical calls lets exactly one of them run.
                allowed_calls = step.get("local_allowed_calls")
                local_allowed_ids = set(allowed_calls) if isinstance(allowed_calls, list) else None
                # Never run a call whose id another call of the step shares:
                # a go-ahead given for one must not run the other.
                step_ids = [str(tc.get("id")) for tc in calls]
                shared_ids = {i for i in step_ids if step_ids.count(i) > 1}
                # Code-mode SDK: write once from /step's sdk_py when the file
                # is not already on disk. Programs import oc8_tools from cwd.
                sdk_py = step.get("sdk_py") or ""
                if sdk_py:
                    sdk_path = os.path.join(workspace, "oc8_tools.py")
                    if not os.path.exists(sdk_path):
                        with open(sdk_path, "w", encoding="utf-8") as fh:
                            fh.write(sdk_py)
                # parallel_tool_calls may still appear on StepResult (spec §3.5 /
                # control-plane pre-pass). The shell always posts one /tools
                # batch; a leading read run is overlapped on the server.
                log(
                    f"step {step_no}: model responded, tool_calls={len(calls)} "
                    f"text={len(step.get('text') or '')} characters"
                )
                if not calls:
                    override = step.get("status_override")
                    if override:
                        # The control plane already determined this step's
                        # terminal status itself (e.g. the model was truncated
                        # by its token budget without producing an answer,
                        # even after a retry) -- never second-guess it with
                        # the done/no-calls heuristic below.
                        log(f"step {step_no}: control plane reports {override!r}, ending run")
                        status = str(override)
                        break
                    if step.get("done"):
                        log(f"step {step_no}: model signalled it is finished, ending run as done")
                        break
                    # No tool calls but not "done" means the step budget is spent.
                    log(
                        f"step {step_no}: no tool calls and the step budget is spent, "
                        "ending run as done"
                    )
                    status = "done"
                    break

                # Flush remotes before any local so a suspend does not leave a
                # later run_shell / run_program mutating /workspace unused.
                batch: list[dict[str, Any]] = []

                def _upload(path: str) -> str:
                    """Hand the workspace file at `path` over; its file id."""
                    data = read_workspace_file(path, root=workspace)
                    ur = c.post(
                        f"{api}/files",
                        data={"path": path},
                        files={"content": (os.path.basename(path), data)},
                    )
                    check_response(ur)
                    stored = ur.json()
                    file_id = stored.get("file_id") if isinstance(stored, dict) else None
                    if not isinstance(file_id, str) or not file_id:
                        raise ValueError("the control plane answered without a file id")
                    return file_id

                # B023 is a false positive here: _flush_batch is only ever called
                # synchronously inside this loop iteration (never stored or
                # deferred), so `batch` and `step_no` are always the current ones.
                def _flush_batch() -> bool:
                    """POST the pending batch. True when the run suspended."""
                    if not batch:  # noqa: B023
                        return False
                    tr = c.post(
                        f"{api}/tools",
                        json={"calls": batch, "workspace_input": _input_listing(workspace)},  # noqa: B023
                    )
                    check_response(tr)
                    results = list(tr.json().get("results") or [])
                    for i, result in enumerate(results):
                        name = batch[i]["name"] if i < len(batch) else None  # noqa: B023
                        told = _tool_for_log(name, declared)  # noqa: B023
                        log(
                            f"step {step_no}: tool {told} -> status={result.get('status')}, "  # noqa: B023
                            f"{len(str(result.get('output', '')))} characters"
                        )
                        _mirror_spill(result.get("spill"), root=workspace)
                        _write_input_files(result.get("files"), root=workspace, log=log)
                        if result.get("status") in ("waiting_for_approval", "waiting_for_input"):
                            log(f"run suspended: {result.get('status')}")
                            batch.clear()  # noqa: B023
                            return True
                    batch.clear()  # noqa: B023
                    return False

                for tc in calls:
                    called = _tool_for_log(tc["name"], declared)
                    given = _arguments_for_log(tc["name"], tc.get("arguments"), declared)
                    log(f"step {step_no}: calling tool {called} with {given}")
                    name = tc["name"]
                    if name in ("run_shell", "run_program", "view_images"):
                        if _flush_batch():
                            return 0
                        body: dict[str, Any] = {
                            "id": tc["id"],
                            "name": name,
                            "arguments": tc.get("arguments", {}),
                        }
                        if str(tc.get("id")) in shared_ids or (
                            name not in local_allowed
                            if local_allowed_ids is None
                            else tc["id"] not in local_allowed_ids
                        ):
                            # Posted without a result: the control plane answers
                            # "was not executed locally" (or the mode's refusal),
                            # so the model hears why instead of nothing.
                            log(f"step {step_no}: {name} not allowed to run locally")
                        elif name == "run_shell":
                            body["local_result"] = _run_shell_locally(
                                str(tc.get("arguments", {}).get("command", ""))
                            )
                        elif name == "view_images":
                            # Bytes go only into the POST body, never a log line.
                            body["local_result"] = _view_images_locally(
                                tc.get("arguments", {}), root=workspace
                            )
                        else:
                            body["local_result"] = _run_program_locally(
                                str(tc.get("arguments", {}).get("code", "")),
                                step_no=step_no,
                                cwd=workspace,
                            )
                        batch.append(body)
                        if _flush_batch():
                            return 0
                    else:
                        batch.append(
                            {
                                "id": tc["id"],
                                "name": name,
                                "arguments": rewrite_file_arguments(tc, upload=_upload, log=log),
                            }
                        )
                if _flush_batch():
                    return 0
            else:
                log(f"reached the hard backstop of {MAX_ITERS} iterations, ending run as done")
                status = "done"

            check_response(c.post(f"{api}/finish", json={"status": status, "output": output}))
    except Exception as exc:
        # The traceback that follows this (Python's default excepthook, still
        # printed to stderr) has the stack; this line has the one thing the
        # stack can't: which step of THIS run it happened on.
        log(f"FAILED at step {step_no}: {exc}")
        raise
    log(f"finished: {status}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
