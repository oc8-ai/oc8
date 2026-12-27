"""The container shell reports WHY the control plane refused it.

When the shell dies, all anyone has is the container log tail (isolated.py logs
the last 800 chars on a non-zero exit). `raise_for_status()` puts only the status
line there -- "Client error '402 Payment Required'" -- while the reason the
control plane gave ("tenant budget exhausted") is thrown away, in the one place
where nobody can re-run the call to find out.
"""

from __future__ import annotations

import base64
import errno
import json
import os
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import httpx
import pytest

from oc8.isolated_shell import (
    InputFileRefused,
    WorkspaceFileRefused,
    _input_listing,
    _mirror_spill,
    _run_program_locally,
    _run_shell_locally,
    _view_images_locally,
    check_response,
    main,
    read_workspace_file,
    rewrite_file_arguments,
    write_input_file,
)

STEP = "http://oc8:8000/api/v1/internal/agent/1234/step"


def _response(status_code: int, payload: dict[str, str]) -> httpx.Response:
    return httpx.Response(status_code, json=payload, request=httpx.Request("POST", STEP))


def test_a_refusal_carries_the_control_planes_reason() -> None:
    with pytest.raises(httpx.HTTPStatusError) as exc:
        check_response(_response(402, {"detail": "tenant budget exhausted"}))

    assert "tenant budget exhausted" in str(exc.value)
    assert "402" in str(exc.value)


def test_a_successful_call_passes_through() -> None:
    check_response(_response(200, {"text": "done"}))  # must not raise


def _run_main(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[httpx.Request], httpx.Response],
    **env: str,
) -> int:
    monkeypatch.setenv("OC8_INTERNAL_URL", "http://internal")
    monkeypatch.setenv("OC8_AGENT_TOKEN", "test-token")
    monkeypatch.setenv("OC8_RUN_ID", "run-1")
    for key, value in env.items():
        monkeypatch.setenv(key, value)

    real_client = httpx.Client

    def fake_client(*, timeout: float, headers: dict[str, str]) -> httpx.Client:
        return real_client(transport=httpx.MockTransport(handler), headers=headers)

    monkeypatch.setattr(httpx, "Client", fake_client)
    return main()


def _is_single_tool_path(path: str) -> bool:
    return path.endswith("/tool") and not path.endswith("/tools")


def test_main_posts_a_single_tools_batch_for_multiple_calls(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Two tool_calls from /step must become one POST /tools — never N /tool."""
    posted_paths: list[str] = []
    tools_bodies: list[dict[str, object]] = []
    steps = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        posted_paths.append(request.url.path)
        if request.url.path.endswith("/step"):
            steps["n"] += 1
            if steps["n"] == 1:
                return httpx.Response(
                    200,
                    json={
                        "done": False,
                        "text": "looking up both",
                        "tool_calls": [
                            {"id": "c1", "name": "get_ticket", "arguments": {}},
                            {"id": "c2", "name": "get_user", "arguments": {"id": "u1"}},
                        ],
                        "declared": {"get_ticket": [], "get_user": ["id"]},
                    },
                )
            return httpx.Response(200, json={"done": True, "text": "All done", "tool_calls": []})
        if request.url.path.endswith("/tools"):
            tools_bodies.append(json.loads(request.content))
            return httpx.Response(
                200,
                json={
                    "results": [
                        {"status": "ok", "output": "ticket #30"},
                        {"status": "ok", "output": "user u1"},
                    ]
                },
            )
        if _is_single_tool_path(request.url.path):
            raise AssertionError("shell must not POST /tool when batching")
        if request.url.path.endswith("/finish"):
            return httpx.Response(200, json={})
        raise AssertionError(f"unexpected request: {request.url.path}")

    exit_code = _run_main(monkeypatch, handler)

    assert exit_code == 0
    tools_posts = [p for p in posted_paths if p.endswith("/tools")]
    tool_posts = [p for p in posted_paths if _is_single_tool_path(p)]
    assert len(tools_posts) == 1
    assert tool_posts == []
    assert len(tools_bodies) == 1
    assert [c["name"] for c in tools_bodies[0]["calls"]] == ["get_ticket", "get_user"]
    err = capsys.readouterr().err
    assert "step 1: calling tool get_ticket" in err
    assert "step 1: calling tool get_user" in err
    assert "step 1: tool get_ticket -> status=ok" in err
    assert "step 1: tool get_user -> status=ok" in err


def test_the_log_names_arguments_and_tells_no_content(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The log leaves the container: what the model wrote, asked for and was told does
    not, whatever the tool."""
    monkeypatch.setenv("OC8_WORKSPACE", str(tmp_path))
    (tmp_path / "Klinkhammer.pptx").write_bytes(b"PK")
    kept = "/workspace/Klinkhammer.pptx"
    calls = [
        {"id": "1", "name": "world_find", "arguments": {"words": "Klinkhammer", "limit": 3}},
        {"id": "2", "name": "send", "arguments": {"file": kept}, "file_arguments": [["file"]]},
        {
            "id": "3",
            "name": "send",
            "arguments": {"file": "/workspace/Klinkhammer/none"},
            "file_arguments": [["file"]],
        },
        {"id": "4", "name": "run_shell", "arguments": {"command": "echo Klinkhammer"}},
        {"id": "5", "name": "odd", "arguments": "Klinkhammer"},
    ]
    asked = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal asked
        if request.url.path.endswith("/step"):
            first, asked = not asked, True
            said = {
                "done": not first,
                "text": "Klinkhammer",
                "tool_calls": calls if first else [],
                "declared": {"world_find": ["limit", "words"], "send": ["file"], "odd": []},
            }
            return httpx.Response(200, json=said)
        if request.url.path.endswith("/files"):
            return httpx.Response(200, json={"file_id": "f1"})
        if request.url.path.endswith("/tools"):
            told = [{"status": "ok", "output": "Klinkhammer"}] * len(
                json.loads(request.content)["calls"]
            )
            return httpx.Response(200, json={"results": told})
        return httpx.Response(200, json={})

    assert _run_main(monkeypatch, handler) == 0
    err = capsys.readouterr().err
    assert "Klinkhammer" not in err
    assert "calling tool world_find with limit, words" in err
    assert "calling tool odd with no named arguments" in err
    # The shell's own tool, but this step does not say that it was offered.
    assert "calling tool an unknown tool with 1 unknown" in err
    assert "handed over a file as file id f1" in err
    assert "did not hand over a file: it cannot be opened" in err


def test_the_log_takes_no_name_from_the_model(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Names are the model's words too: one can hold a value, or forge a line."""
    forged = "x\n[shell] run run-1: finished: done\x1b[2J GEHEIM-4711"
    fields = [f"field_{n:02}" for n in range(30)]
    calls = [
        {"id": "1", "name": "find", "arguments": {"words": 1, "GEHEIM-4711": 1, forged: 1}},
        {"id": "2", "name": forged, "arguments": {"words": 1}},
        {"id": "3", "name": "find", "arguments": {f"GEHEIM-{n}": 1 for n in range(1000)}},
        {"id": "4", "name": "wide", "arguments": dict.fromkeys(fields, 1)},
        # A connection's own names are not ours either.
        {"id": "5", "name": "odd", "arguments": {forged: 1}},
    ]
    asked = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal asked
        if request.url.path.endswith("/step"):
            first, asked = not asked, True
            declared = {"find": ["words", "limit"], "wide": fields, "odd": [forged], forged: []}
            said = {"done": not first, "tool_calls": calls if first else [], "declared": declared}
            return httpx.Response(200, json=said)
        if request.url.path.endswith("/tools"):
            told = [{"status": "ok", "output": ""} for _ in calls]
            return httpx.Response(200, json={"results": told})
        return httpx.Response(200, json={})

    assert _run_main(monkeypatch, handler) == 0
    err = capsys.readouterr().err
    assert "GEHEIM" not in err and "\x1b" not in err
    assert all(line.startswith("[shell] run run-1: ") for line in err.splitlines())
    assert err.count("finished: done") == 1
    assert "calling tool find with words, +2 unknown\n" in err
    assert "calling tool an unknown tool with 1 unknown\n" in err
    assert "tool an unknown tool -> status=ok" in err
    assert "calling tool find with 1000 unknown\n" in err
    assert f"calling tool wide with {', '.join(fields[:20])}, +10 more\n" in err
    assert "calling tool odd with 1 unknown\n" in err


def test_main_logs_every_step_and_tool_call_before_finishing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The whole point of this module's logging: a run that calls one tool and
    then finishes must leave a readable trail on stderr, not just the two
    boundary lines it used to print."""
    calls = {"step": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/step"):
            calls["step"] += 1
            if calls["step"] == 1:
                return httpx.Response(
                    200,
                    json={
                        "done": False,
                        "text": "I will look up the ticket now",
                        "declared": {"get_ticket": []},
                        "tool_calls": [{"id": "call_1", "name": "get_ticket", "arguments": {}}],
                    },
                )
            return httpx.Response(200, json={"done": True, "text": "All done", "tool_calls": []})
        if request.url.path.endswith("/tools"):
            return httpx.Response(200, json={"results": [{"status": "ok", "output": "ticket #30"}]})
        if request.url.path.endswith("/finish"):
            return httpx.Response(200, json={})
        raise AssertionError(f"unexpected request: {request.url.path}")

    exit_code = _run_main(monkeypatch, handler)

    assert exit_code == 0
    err = capsys.readouterr().err
    assert "run run-1: starting" in err
    assert "step 1: calling tool get_ticket" in err
    assert "step 1: tool get_ticket -> status=ok, 10 characters" in err
    assert "step 2: model signalled it is finished" in err
    assert "run run-1: finished: done" in err


def test_main_stops_and_reports_suspension_without_finishing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/step"):
            return httpx.Response(
                200,
                json={
                    "done": False,
                    "text": "",
                    "tool_calls": [{"id": "call_1", "name": "send_email", "arguments": {}}],
                },
            )
        if request.url.path.endswith("/tools"):
            return httpx.Response(
                200,
                json={"results": [{"status": "waiting_for_approval", "output": ""}]},
            )
        raise AssertionError(f"unexpected request: {request.url.path}")

    exit_code = _run_main(monkeypatch, handler)

    assert exit_code == 0
    assert "run suspended: waiting_for_approval" in capsys.readouterr().err


def test_main_honours_a_status_override_from_the_control_plane(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """/step can decide the terminal status itself (e.g. the model was
    truncated by its token budget without producing an answer, even after a
    retry) -- the shell must report that verbatim, never fall back to its
    own done/no-calls heuristic, which would read this as a plain "done"."""
    finish_bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/step"):
            return httpx.Response(
                200,
                json={
                    "done": True,
                    "text": "",
                    "tool_calls": [],
                    "status_override": "failed",
                },
            )
        if request.url.path.endswith("/finish"):
            import json

            finish_bodies.append(json.loads(request.content))
            return httpx.Response(200, json={})
        raise AssertionError(f"unexpected request: {request.url.path}")

    exit_code = _run_main(monkeypatch, handler)

    assert exit_code == 0
    assert finish_bodies == [{"status": "failed", "output": ""}]
    err = capsys.readouterr().err
    assert "control plane reports 'failed'" in err
    assert "run run-1: finished: failed" in err


def test_main_logs_which_step_failed_before_reraising(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/step"):
            return httpx.Response(402, json={"detail": "tenant budget exhausted"})
        raise AssertionError(f"unexpected request: {request.url.path}")

    with pytest.raises(httpx.HTTPStatusError):
        _run_main(monkeypatch, handler)

    assert "FAILED at step 1: 402" in capsys.readouterr().err


def test_run_shell_locally_runs_a_real_command_and_captures_output(tmp_path: Path) -> None:
    result = _run_shell_locally("echo hello", cwd=str(tmp_path))
    assert result["stdout"].strip() == "hello"
    assert result["exit_code"] == 0
    assert result["timed_out"] is False


def test_mirror_spill_writes_under_tool_results(tmp_path: Path) -> None:
    _mirror_spill(
        {"filename": "step-3-search_records.txt", "content": "FULL BODY"},
        root=str(tmp_path),
    )
    dest = tmp_path / "tool-results" / "step-3-search_records.txt"
    assert dest.read_text() == "FULL BODY"


def test_mirror_spill_skips_when_payload_is_missing(tmp_path: Path) -> None:
    _mirror_spill(None, root=str(tmp_path))
    assert not (tmp_path / "tool-results").exists()


def test_main_mirrors_a_spill_from_tool(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("OC8_WORKSPACE", str(tmp_path))
    calls = {"step": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/step"):
            calls["step"] += 1
            if calls["step"] == 1:
                return httpx.Response(
                    200,
                    json={
                        "done": False,
                        "text": "",
                        "tool_calls": [{"id": "c1", "name": "search_records", "arguments": {}}],
                    },
                )
            return httpx.Response(200, json={"done": True, "text": "ok", "tool_calls": []})
        if request.url.path.endswith("/tools"):
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "status": "ok",
                            "output": "preview",
                            "spill": {
                                "filename": "step-1-search_records.txt",
                                "content": "FULL",
                            },
                        }
                    ]
                },
            )
        if request.url.path.endswith("/finish"):
            return httpx.Response(200, json={})
        raise AssertionError(request.url.path)

    assert _run_main(monkeypatch, handler) == 0
    assert (tmp_path / "tool-results" / "step-1-search_records.txt").read_text() == "FULL"


def test_run_shell_locally_captures_a_nonzero_exit_code(tmp_path: Path) -> None:
    result = _run_shell_locally("exit 3", cwd=str(tmp_path))
    assert result["exit_code"] == 3
    assert result["timed_out"] is False


def test_run_program_imports_oc8_tools_from_workspace(tmp_path: Path) -> None:
    """programs/step-N.py must see /workspace/oc8_tools.py via PYTHONPATH."""
    (tmp_path / "oc8_tools.py").write_text("VALUE = 42\n", encoding="utf-8")
    result = _run_program_locally(
        "import oc8_tools\nprint(oc8_tools.VALUE)\n",
        step_no=1,
        cwd=str(tmp_path),
    )
    assert result["exit_code"] == 0, result
    assert "42" in result["stdout"]
    assert result["timed_out"] is False


def test_run_shell_locally_truncates_long_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("oc8.isolated_shell.RUN_SHELL_OUTPUT_CHARS", 10)
    result = _run_shell_locally("python3 -c \"print('x' * 100)\"", cwd=str(tmp_path))
    assert len(result["stdout"]) == 10


def test_run_shell_locally_reports_a_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("oc8.isolated_shell.RUN_SHELL_TIMEOUT_S", 0.1)
    result = _run_shell_locally("sleep 2", cwd=str(tmp_path))
    assert result["timed_out"] is True
    assert result["exit_code"] is None


def test_run_shell_locally_preserves_partial_output_on_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("oc8.isolated_shell.RUN_SHELL_TIMEOUT_S", 0.5)
    result = _run_shell_locally(
        "python3 -c \"import sys, time; print('partial'); sys.stdout.flush(); time.sleep(2)\"",
        cwd=str(tmp_path),
    )
    assert "partial" in result["stdout"]
    assert result["timed_out"] is True


def test_main_executes_run_shell_locally_and_posts_the_result(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """run_shell is the one tool call this file executes itself -- the /tools
    POST must carry the already-computed result, not wait for the backend to
    run anything."""
    tools_bodies: list[dict[str, object]] = []

    # Monkeypatch _run_shell_locally to use tmp_path as the default cwd
    original = _run_shell_locally
    monkeypatch.setattr(
        "oc8.isolated_shell._run_shell_locally",
        lambda command, *, cwd=str(tmp_path): original(command, cwd=cwd),
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/step"):
            if not tools_bodies:
                return httpx.Response(
                    200,
                    json={
                        "done": False,
                        "text": "",
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "name": "run_shell",
                                "arguments": {"command": "echo hi"},
                            }
                        ],
                        "local_allowed": ["run_shell"],
                    },
                )
            return httpx.Response(200, json={"done": True, "text": "done", "tool_calls": []})
        if request.url.path.endswith("/tools"):
            tools_bodies.append(json.loads(request.content))
            return httpx.Response(200, json={"results": [{"status": "ok", "output": "recorded"}]})
        if request.url.path.endswith("/finish"):
            return httpx.Response(200, json={})
        raise AssertionError(f"unexpected request: {request.url.path}")

    exit_code = _run_main(monkeypatch, handler)

    assert exit_code == 0
    assert len(tools_bodies) == 1
    local_result = tools_bodies[0]["calls"][0]["local_result"]
    assert local_result["exit_code"] == 0
    assert "hi" in local_result["stdout"]


# --------------------------------------------------- batched /tools posting


def test_main_posts_all_calls_in_one_tools_body_including_mixed_tiers(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Client-side parallel /tool is gone — mixed tiers still go in one /tools POST."""
    tools_bodies: list[dict[str, object]] = []
    posted_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        posted_paths.append(request.url.path)
        if request.url.path.endswith("/step"):
            if not tools_bodies:
                return httpx.Response(
                    200,
                    json={
                        "done": False,
                        "text": "",
                        "parallel_tool_calls": True,
                        "tool_calls": [
                            {"id": "c1", "name": "read_a", "arguments": {}, "tier": "read"},
                            {"id": "c2", "name": "read_b", "arguments": {}, "tier": "read"},
                            {"id": "c3", "name": "write_a", "arguments": {}, "tier": "modify"},
                            {"id": "c4", "name": "read_c", "arguments": {}, "tier": "read"},
                        ],
                    },
                )
            return httpx.Response(200, json={"done": True, "text": "done", "tool_calls": []})
        if request.url.path.endswith("/tools"):
            body = json.loads(request.content)
            tools_bodies.append(body)
            return httpx.Response(
                200,
                json={
                    "results": [
                        {"status": "ok", "output": f"{c['id']} done"} for c in body["calls"]
                    ]
                },
            )
        if _is_single_tool_path(request.url.path):
            raise AssertionError("shell must not POST /tool")
        if request.url.path.endswith("/finish"):
            return httpx.Response(200, json={})
        raise AssertionError(f"unexpected request: {request.url.path}")

    exit_code = _run_main(monkeypatch, handler)

    assert exit_code == 0
    assert len([p for p in posted_paths if p.endswith("/tools")]) == 1
    assert [c["id"] for c in tools_bodies[0]["calls"]] == ["c1", "c2", "c3", "c4"]


def test_main_checks_suspend_status_in_order_after_the_batch_completes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Results from /tools are checked for waiting_for_approval /
    waiting_for_input in original list order — first suspend wins."""
    tools_bodies: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/step"):
            return httpx.Response(
                200,
                json={
                    "done": False,
                    "text": "",
                    "parallel_tool_calls": True,
                    "tool_calls": [
                        {"id": "c1", "name": "read_a", "arguments": {}, "tier": "read"},
                        {"id": "c2", "name": "read_b", "arguments": {}, "tier": "read"},
                        {"id": "c3", "name": "write_a", "arguments": {}, "tier": "modify"},
                    ],
                },
            )
        if request.url.path.endswith("/tools"):
            body = json.loads(request.content)
            tools_bodies.append(body)
            # Control plane returns results up through the first suspend
            # (same early-stop shape as POST /tools on the server).
            return httpx.Response(
                200,
                json={
                    "results": [
                        {"status": "ok", "output": ""},
                        {"status": "waiting_for_approval", "output": ""},
                    ]
                },
            )
        raise AssertionError(f"unexpected request: {request.url.path}")

    exit_code = _run_main(monkeypatch, handler)

    assert exit_code == 0
    assert len(tools_bodies) == 1
    assert [c["id"] for c in tools_bodies[0]["calls"]] == ["c1", "c2", "c3"]
    assert "run suspended: waiting_for_approval" in capsys.readouterr().err


def test_main_does_not_run_a_later_local_after_an_earlier_suspend(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """If an earlier /tools result suspends, a later run_shell must not execute."""
    tools_bodies: list[dict[str, object]] = []
    shell_runs = {"n": 0}

    def counting_shell(command: str, *, cwd: str = "/workspace") -> dict[str, object]:
        shell_runs["n"] += 1
        return {"stdout": "nope", "stderr": "", "exit_code": 0, "timed_out": False}

    monkeypatch.setattr("oc8.isolated_shell._run_shell_locally", counting_shell)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/step"):
            return httpx.Response(
                200,
                json={
                    "done": False,
                    "text": "",
                    "tool_calls": [
                        {"id": "c1", "name": "ask_user", "arguments": {"question": "?"}},
                        {
                            "id": "c2",
                            "name": "run_shell",
                            "arguments": {"command": "echo should-not-run"},
                        },
                    ],
                },
            )
        if request.url.path.endswith("/tools"):
            body = json.loads(request.content)
            tools_bodies.append(body)
            # Only the remote call was posted — shell must flush before the local.
            assert [c["id"] for c in body["calls"]] == ["c1"]
            return httpx.Response(
                200,
                json={"results": [{"status": "waiting_for_input", "output": "?"}]},
            )
        raise AssertionError(f"unexpected request: {request.url.path}")

    exit_code = _run_main(monkeypatch, handler)

    assert exit_code == 0
    assert shell_runs["n"] == 0
    assert len(tools_bodies) == 1
    assert "run suspended: waiting_for_input" in capsys.readouterr().err


def test_main_ignores_parallel_tool_calls_flag_on_step(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """parallel_tool_calls on StepResult is unused by the shell; batching
    is always one /tools POST regardless of the flag."""
    posted_paths: list[str] = []
    steps = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        posted_paths.append(request.url.path)
        if request.url.path.endswith("/step"):
            steps["n"] += 1
            if steps["n"] == 1:
                return httpx.Response(
                    200,
                    json={
                        "done": False,
                        "text": "",
                        "parallel_tool_calls": False,
                        "tool_calls": [
                            {"id": "c1", "name": "read_a", "arguments": {}, "tier": "read"},
                            {"id": "c2", "name": "read_b", "arguments": {}, "tier": "read"},
                        ],
                    },
                )
            return httpx.Response(200, json={"done": True, "text": "done", "tool_calls": []})
        if request.url.path.endswith("/tools"):
            return httpx.Response(
                200,
                json={
                    "results": [
                        {"status": "ok", "output": "c1 done"},
                        {"status": "ok", "output": "c2 done"},
                    ]
                },
            )
        if request.url.path.endswith("/finish"):
            return httpx.Response(200, json={})
        raise AssertionError(f"unexpected request: {request.url.path}")

    exit_code = _run_main(monkeypatch, handler)

    assert exit_code == 0
    assert len([p for p in posted_paths if p.endswith("/tools")]) == 1
    assert [p for p in posted_paths if _is_single_tool_path(p)] == []


# --------------------------------------------------- local execution is the PEP's call


def _shell_step_handler(
    step_extra: dict[str, object], tools_bodies: list[dict[str, object]]
) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/step"):
            if not tools_bodies:
                return httpx.Response(
                    200,
                    json={
                        "done": False,
                        "text": "",
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "name": "run_shell",
                                "arguments": {"command": "echo hi"},
                            },
                            {
                                "id": "call_2",
                                "name": "run_program",
                                "arguments": {"code": "print('hi')"},
                            },
                        ],
                        **step_extra,
                    },
                )
            return httpx.Response(200, json={"done": True, "text": "done", "tool_calls": []})
        if request.url.path.endswith("/tools"):
            tools_bodies.append(json.loads(request.content))
            return httpx.Response(
                200,
                json={"results": [{"status": "denied", "output": "ERROR: not executed locally"}]},
            )
        if request.url.path.endswith("/finish"):
            return httpx.Response(200, json={})
        raise AssertionError(f"unexpected request: {request.url.path}")

    return handler


@pytest.mark.parametrize(
    "step_extra",
    [
        pytest.param({}, id="an older backend says nothing"),
        pytest.param({"local_allowed": []}, id="withheld, e.g. under /plan"),
    ],
)
def test_main_runs_nothing_locally_that_the_control_plane_did_not_allow(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    step_extra: dict[str, object],
) -> None:
    """The shell runs a command BEFORE /tools decides on it, so /tools' DENY
    comes too late to stop it. Without the control plane's go-ahead in /step,
    nothing executes -- and the call is still posted, without a result, so the
    model gets the refusal instead of silence."""
    executed: list[str] = []

    def _record(source: str, **_: object) -> dict[str, object]:
        executed.append(source)
        return {}

    monkeypatch.setattr("oc8.isolated_shell._run_shell_locally", _record)
    monkeypatch.setattr("oc8.isolated_shell._run_program_locally", _record)
    tools_bodies: list[dict[str, object]] = []

    assert _run_main(monkeypatch, _shell_step_handler(step_extra, tools_bodies)) == 0

    assert executed == []
    posted = [call for body in tools_bodies for call in body["calls"]]  # type: ignore[attr-defined]
    assert [c["name"] for c in posted] == ["run_shell", "run_program"]
    assert all("local_result" not in c for c in posted)


def test_main_runs_only_the_calls_the_control_plane_allowed_by_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review of round 6: one approval for two identical calls lets one of
    them run. Where /step names calls by id, the shell follows the ids --
    not the tool names, which can only allow both or neither."""
    executed: list[str] = []

    def _record(source: str, **_: object) -> dict[str, object]:
        executed.append(source)
        return {}

    monkeypatch.setattr("oc8.isolated_shell._run_shell_locally", _record)
    monkeypatch.setattr("oc8.isolated_shell._run_program_locally", _record)
    tools_bodies: list[dict[str, object]] = []
    step_extra = {"local_allowed": ["run_shell", "run_program"], "local_allowed_calls": ["call_1"]}

    assert _run_main(monkeypatch, _shell_step_handler(step_extra, tools_bodies)) == 0

    assert executed == ["echo hi"]
    posted = [call for body in tools_bodies for call in body["calls"]]  # type: ignore[attr-defined]
    assert ["local_result" in c for c in posted] == [True, False]


def test_main_runs_no_call_whose_id_another_call_shares(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Security scan: the go-ahead is given per call id, and a model's ids are
    not unique. Two calls sharing one id run neither, whatever /step allowed."""
    executed: list[str] = []

    def _record(source: str, **_: object) -> dict[str, object]:
        executed.append(source)
        return {}

    monkeypatch.setattr("oc8.isolated_shell._run_shell_locally", _record)
    tools_bodies: list[dict[str, object]] = []
    step_extra = {
        "tool_calls": [
            {"id": "call_1", "name": "run_shell", "arguments": {"command": "ls"}},
            {"id": "call_1", "name": "run_shell", "arguments": {"command": "rm -rf x"}},
        ],
        "local_allowed": ["run_shell"],
        "local_allowed_calls": ["call_1"],
    }

    assert _run_main(monkeypatch, _shell_step_handler(step_extra, tools_bodies)) == 0

    assert executed == []


# --- files a tool fetched, written into /workspace/input --------------------------


def _placed(path: str, data: bytes = b"PK\x03\x04deck") -> dict[str, object]:
    return {
        "path": path,
        "file_id": "00000000-0000-0000-0000-000000000001",
        "content_b64": base64.b64encode(data).decode(),
        "size": len(data),
        "mime_type": "application/pdf",
    }


def test_write_input_file_writes_the_bytes_at_the_path(tmp_path: Path) -> None:
    written = write_input_file(_placed("/workspace/input/Q3 review.pptx"), root=str(tmp_path))
    target = tmp_path / "input" / "Q3 review.pptx"
    assert written == str(target)
    assert target.read_bytes() == b"PK\x03\x04deck"
    # Nothing half-written is left beside it.
    assert [p.name for p in (tmp_path / "input").iterdir()] == ["Q3 review.pptx"]


def test_write_input_file_writes_an_empty_file(tmp_path: Path) -> None:
    write_input_file(_placed("/workspace/input/empty.txt", b""), root=str(tmp_path))
    assert (tmp_path / "input" / "empty.txt").read_bytes() == b""


@pytest.mark.parametrize(
    "path",
    [
        "/workspace/input/../oc8_tools.py",
        "/workspace/input/..",
        "/workspace/input/.",
        "/workspace/input/",
        "/workspace/input/sub/x.pdf",
        "/workspace/input/a\\..\\b.pdf",
        "/workspace/output/x.pdf",
        "/etc/passwd",
        "x.pdf",
        "/workspace/input/x\x00.pdf",
    ],
)
def test_write_input_file_refuses_a_path_outside_the_input_directory(
    tmp_path: Path, path: str
) -> None:
    with pytest.raises(InputFileRefused):
        write_input_file(_placed(path), root=str(tmp_path))
    assert not (tmp_path / "oc8_tools.py").exists()
    assert not (tmp_path / "output").exists()


def test_write_input_file_refuses_a_symlinked_input_directory(tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "input").symlink_to(elsewhere)
    with pytest.raises(InputFileRefused):
        write_input_file(_placed("/workspace/input/x.pdf"), root=str(workspace))
    assert list(elsewhere.iterdir()) == []


def test_write_input_file_refuses_to_write_through_a_symlink(tmp_path: Path) -> None:
    (tmp_path / "input").mkdir()
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me")
    (tmp_path / "input" / "x.pdf").symlink_to(victim)
    with pytest.raises(InputFileRefused):
        write_input_file(_placed("/workspace/input/x.pdf"), root=str(tmp_path))
    assert victim.read_text() == "keep me"


def test_write_input_file_never_overwrites_a_file_already_there(tmp_path: Path) -> None:
    (tmp_path / "input").mkdir()
    (tmp_path / "input" / "x.pdf").write_bytes(b"mine")
    with pytest.raises(InputFileRefused):
        write_input_file(_placed("/workspace/input/x.pdf"), root=str(tmp_path))
    assert (tmp_path / "input" / "x.pdf").read_bytes() == b"mine"
    assert [p.name for p in (tmp_path / "input").iterdir()] == ["x.pdf"]


def test_write_input_file_refuses_bytes_that_do_not_match_the_size(tmp_path: Path) -> None:
    entry = _placed("/workspace/input/x.pdf")
    entry["size"] = 3
    with pytest.raises(InputFileRefused):
        write_input_file(entry, root=str(tmp_path))
    assert not (tmp_path / "input" / "x.pdf").exists()


def test_input_listing_names_what_is_there(tmp_path: Path) -> None:
    assert _input_listing(str(tmp_path)) == []
    (tmp_path / "input").mkdir()
    (tmp_path / "input" / "b.pdf").write_bytes(b"")
    (tmp_path / "input" / "a.pdf").write_bytes(b"")
    assert _input_listing(str(tmp_path)) == ["a.pdf", "b.pdf"]


def test_main_writes_a_fetched_file_and_reports_what_input_holds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("OC8_WORKSPACE", str(tmp_path))
    (tmp_path / "input").mkdir()
    (tmp_path / "input" / "brief.docx").write_bytes(b"seeded")
    bodies: list[dict[str, object]] = []
    calls = {"step": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/step"):
            calls["step"] += 1
            if calls["step"] == 1:
                return httpx.Response(
                    200,
                    json={
                        "done": False,
                        "text": "",
                        "tool_calls": [{"id": "c1", "name": "files_download", "arguments": {}}],
                    },
                )
            return httpx.Response(200, json={"done": True, "text": "ok", "tool_calls": []})
        if request.url.path.endswith("/tools"):
            bodies.append(json.loads(request.content))
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "status": "ok",
                            "output": "fetched",
                            "files": [
                                _placed("/workspace/input/deck.pptx"),
                                _placed("/workspace/input/../escape.pptx"),
                            ],
                        }
                    ]
                },
            )
        if request.url.path.endswith("/finish"):
            return httpx.Response(200, json={})
        raise AssertionError(request.url.path)

    assert _run_main(monkeypatch, handler) == 0
    assert bodies[0]["workspace_input"] == ["brief.docx"]
    assert (tmp_path / "input" / "deck.pptx").read_bytes() == b"PK\x03\x04deck"
    assert not (tmp_path / "escape.pptx").exists()
    err = capsys.readouterr().err
    assert "wrote a file (" in err
    assert "refused to write a file: it does not name a file directly in" in err
    assert "deck" not in err and "escape" not in err
    # The bytes never reach the log.
    assert base64.b64encode(b"PK\x03\x04deck").decode() not in err


@pytest.mark.parametrize("code", [errno.EPERM, errno.EXDEV, errno.ENOTSUP])
def test_write_input_file_falls_back_to_a_rename_without_hard_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    def no_links(*args: object, **kwargs: object) -> None:
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr(os, "link", no_links)
    write_input_file(_placed("/workspace/input/deck.pptx"), root=str(tmp_path))
    assert (tmp_path / "input" / "deck.pptx").read_bytes() == b"PK\x03\x04deck"
    assert [p.name for p in (tmp_path / "input").iterdir()] == ["deck.pptx"]


def test_the_rename_fallback_still_never_overwrites(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_links(*args: object, **kwargs: object) -> None:
        raise OSError(errno.EPERM, "no links")

    monkeypatch.setattr(os, "link", no_links)
    (tmp_path / "input").mkdir()
    (tmp_path / "input" / "x.pdf").write_bytes(b"mine")
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me")
    (tmp_path / "input" / "y.pdf").symlink_to(victim)
    for name in ("x.pdf", "y.pdf"):
        with pytest.raises(InputFileRefused):
            write_input_file(_placed(f"/workspace/input/{name}"), root=str(tmp_path))
    assert (tmp_path / "input" / "x.pdf").read_bytes() == b"mine"
    assert victim.read_text() == "keep me"
    assert sorted(p.name for p in (tmp_path / "input").iterdir()) == ["x.pdf", "y.pdf"]


def test_main_writes_the_files_a_step_hands_back_and_sends_its_listing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("OC8_WORKSPACE", str(tmp_path))
    (tmp_path / "input").mkdir()
    (tmp_path / "input" / "brief.docx").write_bytes(b"seeded")
    step_bodies: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/step"):
            step_bodies.append(json.loads(request.content))
            return httpx.Response(
                200,
                json={
                    "done": True,
                    "text": "ok",
                    "tool_calls": [],
                    "files": [_placed("/workspace/input/held.pptx")],
                },
            )
        if request.url.path.endswith("/finish"):
            return httpx.Response(200, json={})
        raise AssertionError(request.url.path)

    assert _run_main(monkeypatch, handler) == 0
    assert step_bodies[0]["workspace_input"] == ["brief.docx"]
    assert (tmp_path / "input" / "held.pptx").read_bytes() == b"PK\x03\x04deck"


# --- putting a workspace file back by reference -------------------------------

DECK = b"PK\x03\x04 the deck the person approves \x00\x01" * 50


def _put_back_step(arguments: Mapping[str, object], file_arguments: object) -> dict[str, object]:
    call: dict[str, object] = {
        "id": "c1",
        "name": "files_update_content",
        "arguments": dict(arguments),
    }
    if file_arguments is not None:
        call["file_arguments"] = file_arguments
    return {"done": False, "text": "", "tool_calls": [call]}


def _put_back_handler(
    step: dict[str, object], uploads: list[bytes], posted: list[dict[str, object]]
) -> Callable[[httpx.Request], httpx.Response]:
    steps = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/step"):
            steps["n"] += 1
            if steps["n"] == 1:
                return httpx.Response(200, json=step)
            return httpx.Response(200, json={"done": True, "text": "ok", "tool_calls": []})
        if path.endswith("/files"):
            uploads.append(request.read())
            return httpx.Response(
                200,
                json={
                    "file_id": f"file-{len(uploads)}",
                    "name": "deck.pptx",
                    "size": len(DECK),
                    "mime_type": "application/octet-stream",
                },
            )
        if path.endswith("/tools"):
            posted.append(json.loads(request.content))
            return httpx.Response(200, json={"results": [{"status": "ok", "output": "done"}]})
        if path.endswith("/finish"):
            return httpx.Response(200, json={})
        raise AssertionError(path)

    return handler


def test_main_hands_a_workspace_file_over_and_posts_its_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The call that reaches the control plane -- and an approval held on it
    -- names the file by the id the upload returned, never by its path."""
    monkeypatch.setenv("OC8_WORKSPACE", str(tmp_path))
    (tmp_path / "output").mkdir()
    (tmp_path / "output" / "deck.pptx").write_bytes(DECK)
    uploads: list[bytes] = []
    posted: list[dict[str, object]] = []
    step = _put_back_step(
        {"driveId": "d1", "itemId": "i1", "file": "/workspace/output/deck.pptx"}, [["file"]]
    )

    assert _run_main(monkeypatch, _put_back_handler(step, uploads, posted)) == 0

    (upload,) = uploads
    assert DECK in upload
    assert b'name="path"' in upload and b"/workspace/output/deck.pptx" in upload
    (body,) = posted
    calls = body["calls"]
    assert isinstance(calls, list)
    assert calls[0]["arguments"] == {"driveId": "d1", "itemId": "i1", "file": "file-1"}


def test_main_leaves_a_call_without_file_arguments_alone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Only an argument /step names as a file argument is a file: a text
    that happens to look like a workspace path stays text."""
    monkeypatch.setenv("OC8_WORKSPACE", str(tmp_path))
    (tmp_path / "output").mkdir()
    (tmp_path / "output" / "deck.pptx").write_bytes(DECK)
    uploads: list[bytes] = []
    posted: list[dict[str, object]] = []
    arguments = {"driveId": "d1", "content": "/workspace/output/deck.pptx"}
    step = _put_back_step(arguments, None)

    assert _run_main(monkeypatch, _put_back_handler(step, uploads, posted)) == 0

    assert uploads == []
    calls = posted[0]["calls"]
    assert isinstance(calls, list)
    assert calls[0]["arguments"] == arguments


def test_main_refuses_a_path_outside_the_workspace_and_uploads_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("OC8_WORKSPACE", str(tmp_path / "workspace"))
    (tmp_path / "workspace").mkdir()
    (tmp_path / "secret.pptx").write_bytes(b"not the agent's")
    uploads: list[bytes] = []
    posted: list[dict[str, object]] = []
    step = _put_back_step(
        {"driveId": "d1", "itemId": "i1", "file": "/workspace/../secret.pptx"}, [["file"]]
    )

    assert _run_main(monkeypatch, _put_back_handler(step, uploads, posted)) == 0

    assert uploads == []
    calls = posted[0]["calls"]
    assert isinstance(calls, list)
    # Left as written: the control plane refuses it as naming no file.
    assert calls[0]["arguments"]["file"] == "/workspace/../secret.pptx"
    assert "did not hand over" in capsys.readouterr().err


@pytest.mark.parametrize(
    "path", ["/etc/passwd", "/workspace/../secret.pptx", "/workspace/", "/workspace/link.pptx"]
)
def test_read_workspace_file_refuses_what_is_not_a_workspace_file(
    tmp_path: Path, path: str
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    (tmp_path / "secret.pptx").write_bytes(b"secret")
    (root / "link.pptx").symlink_to(tmp_path / "secret.pptx")
    with pytest.raises(WorkspaceFileRefused):
        read_workspace_file(path, root=str(root))


def test_read_workspace_file_refuses_a_directory_and_a_file_over_the_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "output").mkdir()
    (tmp_path / "output" / "big.pptx").write_bytes(b"x" * 11)
    monkeypatch.setattr("oc8.isolated_shell.MAX_WORKSPACE_FILE_BYTES", 10)
    with pytest.raises(WorkspaceFileRefused):
        read_workspace_file("/workspace/output", root=str(tmp_path))
    with pytest.raises(WorkspaceFileRefused, match="MB"):
        read_workspace_file("/workspace/output/big.pptx", root=str(tmp_path))


def test_read_workspace_file_reads_an_empty_file(tmp_path: Path) -> None:
    (tmp_path / "output").mkdir()
    (tmp_path / "output" / "empty.txt").write_bytes(b"")
    assert read_workspace_file("/workspace/output/empty.txt", root=str(tmp_path)) == b""


def test_rewrite_hands_each_path_over_once_and_reaches_nested_file_arguments() -> None:
    uploaded: list[str] = []

    def upload(path: str) -> str:
        uploaded.append(path)
        return f"id-{len(uploaded)}"

    call = {
        "arguments": {
            "attachments": [
                {"file": "/workspace/output/a.pdf"},
                {"file": "/workspace/output/a.pdf"},
                {"file": "0f4c2a51-0000-4000-8000-000000000000"},
            ],
            "cover": "/workspace/output/b.png",
        },
        "file_arguments": [["attachments", "*", "file"], ["cover"]],
    }

    rewritten = rewrite_file_arguments(call, upload=upload, log=lambda _: None)

    assert uploaded == ["/workspace/output/a.pdf", "/workspace/output/b.png"]
    assert rewritten == {
        "attachments": [
            {"file": "id-1"},
            {"file": "id-1"},
            {"file": "0f4c2a51-0000-4000-8000-000000000000"},
        ],
        "cover": "id-2",
    }
    # The call as the model made it is left untouched.
    assert call["arguments"]["cover"] == "/workspace/output/b.png"  # type: ignore[index]


@pytest.mark.parametrize("answer", [b"not json", b'{"name": "deck.pptx"}', b'["file-1"]'])
def test_main_leaves_the_path_when_the_hand_over_answer_is_malformed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    answer: bytes,
) -> None:
    monkeypatch.setenv("OC8_WORKSPACE", str(tmp_path))
    (tmp_path / "output").mkdir()
    (tmp_path / "output" / "deck.pptx").write_bytes(DECK)
    posted: list[dict[str, object]] = []
    step = _put_back_step({"itemId": "i1", "file": "/workspace/output/deck.pptx"}, [["file"]])
    inner = _put_back_handler(step, [], posted)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/files"):
            return httpx.Response(200, content=answer)
        return inner(request)

    assert _run_main(monkeypatch, handler) == 0

    calls = posted[0]["calls"]
    assert isinstance(calls, list)
    assert calls[0]["arguments"]["file"] == "/workspace/output/deck.pptx"
    assert "could not hand over" in capsys.readouterr().err


@pytest.mark.parametrize("arguments", [["a", "b"], "text", None, 7])
def test_rewrite_passes_arguments_that_are_no_object_through(arguments: object) -> None:
    call = {"arguments": arguments, "file_arguments": [["file"]]}
    assert rewrite_file_arguments(call, upload=lambda _: "id", log=lambda _: None) == arguments


def test_rewrite_follows_a_maps_other_values() -> None:
    call = {
        "arguments": {"files": {"note": "/workspace/output/n.txt", "a": "/workspace/output/a.txt"}},
        "file_arguments": [["files", {"other_than": ["note"]}]],
    }
    rewritten = rewrite_file_arguments(call, upload=lambda _: "id-a", log=lambda _: None)
    assert rewritten == {"files": {"note": "/workspace/output/n.txt", "a": "id-a"}}


# --------------------------------------------------- view_images reads locally

_PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x03\x00\x00\x00\x02\x08\x02\x00\x00\x00"


def _view_workspace(tmp_path: Path) -> Path:
    root = tmp_path / "workspace"
    (root / "tmp").mkdir(parents=True)
    (root / "tmp" / "slide-1.png").write_bytes(_PNG)
    (root / "tmp" / "photo.jpg").write_bytes(b"\xff\xd8\xff\xe0jpeg")
    (root / "tmp" / "chart.webp").write_bytes(b"RIFF\x00\x00\x00\x00WEBPVP8 ")
    (tmp_path / "secret.png").write_bytes(_PNG)
    (root / "tmp" / "link.png").symlink_to(tmp_path / "secret.png")
    (root / "tmp" / "script.png").write_bytes(b"#!/bin/sh\nrm -rf /\n")
    return root


def test_view_images_locally_reads_png_jpeg_and_webp(tmp_path: Path) -> None:
    root = _view_workspace(tmp_path)
    paths = ["/workspace/tmp/slide-1.png", "/workspace/tmp/photo.jpg", "/workspace/tmp/chart.webp"]
    result = _view_images_locally({"paths": paths}, root=str(root))
    assert result["errors"] == []
    assert [(i["path"], i["content_type"]) for i in result["images"]] == [
        ("/workspace/tmp/slide-1.png", "image/png"),
        ("/workspace/tmp/photo.jpg", "image/jpeg"),
        ("/workspace/tmp/chart.webp", "image/webp"),
    ]
    assert base64.b64decode(result["images"][0]["data_b64"]) == _PNG


@pytest.mark.parametrize(
    ("path", "reason"),
    [
        pytest.param("/workspace/tmp/link.png", "leads outside the workspace", id="symlink"),
        pytest.param("/etc/passwd", "is not under /workspace/", id="outside"),
        pytest.param("/workspace/../secret.png", "leads outside the workspace", id="dotdot"),
        pytest.param("/workspace/tmp/script.png", "not a PNG, JPEG or WebP image", id="renamed"),
        pytest.param("/workspace/tmp/missing.png", "cannot be opened", id="missing"),
    ],
)
def test_view_images_locally_refuses_each_bad_path_clearly(
    tmp_path: Path, path: str, reason: str
) -> None:
    root = _view_workspace(tmp_path)
    result = _view_images_locally({"paths": [path]}, root=str(root))
    assert result["images"] == []
    assert len(result["errors"]) == 1
    assert result["errors"][0]["path"] == path
    assert reason in result["errors"][0]["reason"]


def test_view_images_locally_refuses_a_huge_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _view_workspace(tmp_path)
    (root / "tmp" / "huge.png").write_bytes(_PNG + b"\x00" * 64)
    monkeypatch.setattr("oc8.isolated_shell.VIEW_IMAGE_MAX_BYTES", 32)
    result = _view_images_locally({"paths": ["/workspace/tmp/huge.png"]}, root=str(root))
    assert result["images"] == []
    assert "an image can be handed over up to" in result["errors"][0]["reason"]


def test_view_images_locally_never_reads_an_image_past_its_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The size comes from the file's stat: an oversized image is refused
    before a byte of it is read, not after up to 25 MiB were loaded."""
    root = _view_workspace(tmp_path)
    (root / "tmp" / "huge.png").write_bytes(_PNG + b"\x00" * 64)
    monkeypatch.setattr("oc8.isolated_shell.VIEW_IMAGE_MAX_BYTES", 32)

    def no_read(*args: object, **kwargs: object) -> object:
        raise AssertionError("an oversized image was opened for reading")

    monkeypatch.setattr("oc8.isolated_shell.os.fdopen", no_read)
    result = _view_images_locally({"paths": ["/workspace/tmp/huge.png"]}, root=str(root))
    assert result["images"] == []
    assert "is 93 bytes; an image can be handed over up to" in result["errors"][0]["reason"]


def test_the_shell_s_view_images_limits_match_the_control_plane_s() -> None:
    """The shell runs in the agent's image without oc8 installed, so it keeps
    its own copy of the limits; the control plane checks again by its own."""
    from oc8 import isolated_shell
    from oc8.agent import view_images

    assert isolated_shell.VIEW_IMAGE_MAX_BYTES == view_images.MAX_IMAGE_BYTES
    assert isolated_shell.VIEW_IMAGES_MAX_PATHS == view_images.MAX_PATHS
    assert isolated_shell.VIEW_IMAGE_MAX_BYTES == 2 * 1024 * 1024


def test_view_images_locally_refuses_ten_paths_without_reading_any(tmp_path: Path) -> None:
    root = _view_workspace(tmp_path)
    result = _view_images_locally({"paths": ["/workspace/tmp/slide-1.png"] * 10}, root=str(root))
    assert result == {
        "images": [],
        "errors": [{"path": "", "reason": "at most 4 images per call; 10 were given"}],
    }


@pytest.mark.parametrize("arguments", [{}, {"paths": []}, {"paths": "/workspace/a.png"}, None])
def test_view_images_locally_refuses_arguments_that_name_no_paths(
    tmp_path: Path, arguments: object
) -> None:
    result = _view_images_locally(arguments, root=str(tmp_path))
    assert result["images"] == []
    assert "paths must be a list" in result["errors"][0]["reason"]


def test_main_reads_view_images_locally_and_never_logs_the_bytes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    root = _view_workspace(tmp_path)
    tools_bodies: list[dict[str, Any]] = []
    calls = [
        {"id": "c1", "name": "run_shell", "arguments": {"command": "true"}},
        {"id": "c2", "name": "view_images", "arguments": {"paths": ["/workspace/tmp/slide-1.png"]}},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/step"):
            if tools_bodies:
                return httpx.Response(200, json={"done": True, "text": "ok", "tool_calls": []})
            return httpx.Response(
                200,
                json={
                    "done": False,
                    "text": "",
                    "tool_calls": calls,
                    "local_allowed": ["run_shell", "view_images"],
                },
            )
        if request.url.path.endswith("/tools"):
            tools_bodies.append(json.loads(request.content))
            return httpx.Response(200, json={"results": [{"status": "ok", "output": "Showing"}]})
        if request.url.path.endswith("/finish"):
            return httpx.Response(200, json={})
        raise AssertionError(request.url.path)

    monkeypatch.setattr(
        "oc8.isolated_shell._run_shell_locally", lambda command, **_: {"exit_code": 0}
    )
    assert _run_main(monkeypatch, handler, OC8_WORKSPACE=str(root)) == 0

    posted = [call for body in tools_bodies for call in body["calls"]]
    assert [c["name"] for c in posted] == ["run_shell", "view_images"]
    image = posted[1]["local_result"]["images"][0]
    assert image["path"] == "/workspace/tmp/slide-1.png"
    assert image["data_b64"] == base64.b64encode(_PNG).decode()
    assert image["data_b64"] not in capsys.readouterr().err


def test_main_does_not_read_a_view_images_the_control_plane_withheld(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """No vision, or a mode that withholds it: no go-ahead, nothing read."""
    root = _view_workspace(tmp_path)
    tools_bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/step"):
            if tools_bodies:
                return httpx.Response(200, json={"done": True, "text": "ok", "tool_calls": []})
            call = {
                "id": "c1",
                "name": "view_images",
                "arguments": {"paths": ["/workspace/tmp/slide-1.png"]},
            }
            return httpx.Response(
                200, json={"done": False, "text": "", "tool_calls": [call], "local_allowed": []}
            )
        if request.url.path.endswith("/tools"):
            tools_bodies.append(json.loads(request.content))
            return httpx.Response(200, json={"results": [{"status": "denied", "output": "ERROR"}]})
        if request.url.path.endswith("/finish"):
            return httpx.Response(200, json={})
        raise AssertionError(request.url.path)

    assert _run_main(monkeypatch, handler, OC8_WORKSPACE=str(root)) == 0
    assert "local_result" not in tools_bodies[0]["calls"][0]
