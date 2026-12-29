from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path

import pytest

from oc8.config import get_settings
from oc8.runtime_provisioner.app import _default_policy
from oc8.runtime_provisioner.policy import ProvisionerPolicy
from oc8.sandbox.reaper import RUN_LABEL
from oc8.sandbox.types import BindMount, SandboxError, SandboxSpec


def _policy() -> ProvisionerPolicy:
    return ProvisionerPolicy(
        allowed_images={"oc8-runtime:1", "nanoclaw-agent:1", "nanoclaw-provisioner:1"},
        agent_network="oc8_agents",
        session_root="/var/lib/oc8/sessions",
        platform_mounts={"/opt/nanoclaw/runner": "/app/src"},
    )


def test_policy_rejects_an_arbitrary_image() -> None:
    with pytest.raises(SandboxError, match="image"):
        _policy().validate(SandboxSpec(image="attacker:latest"))


def test_policy_rejects_host_or_default_network() -> None:
    with pytest.raises(SandboxError, match="network"):
        _policy().validate(SandboxSpec(image="oc8-runtime:1", network_disabled=False))
    with pytest.raises(SandboxError, match="network"):
        _policy().validate(
            SandboxSpec(image="oc8-runtime:1", network_disabled=False, network="host")
        )


def test_policy_rejects_a_mount_outside_allowed_roots() -> None:
    with pytest.raises(SandboxError, match="mount"):
        _policy().validate(
            SandboxSpec(
                image="oc8-runtime:1",
                mounts=[BindMount("/etc", "/workspace/etc")],
            )
        )


RUN = "0198c0de-0000-7000-8000-000000000001"
OTHER = "0198c0de-0000-7000-8000-000000000002"


def _asks(tmp_path: Path, source: str, *, run: str | None = RUN) -> SandboxSpec:
    policy = replace(_policy(), session_root=str(tmp_path))
    return policy.validate(
        SandboxSpec(
            image="oc8-runtime:1",
            labels={} if run is None else {RUN_LABEL: run},
            mounts=[BindMount(f"{tmp_path}/{source}", "/workspace", readonly=False)],
        )
    )


def _folder_of_a_run(tmp_path: Path, run: str = RUN) -> Path:
    session = tmp_path / "sessions" / "an-agent" / run
    (session / "agent").mkdir(parents=True)
    (session / "agent" / "CLAUDE.md").write_text("x")
    return session


def test_policy_allows_both_writable_and_read_only_mounts_inside_the_session_root(
    tmp_path: Path,
) -> None:
    """The session root's boundary is the per-run path, not the mount's mode.

    The headless-CLI runtimes generate a config file per run (a run-scoped
    token, the MCP endpoint, an approval policy) and mount it read-only so the
    agent's own file tools cannot rewrite how it is governed. Such a file cannot
    be registered in `platform_mounts`, which is fixed at startup.
    """
    session = _folder_of_a_run(tmp_path)
    (tmp_path / RUN).mkdir()
    normalized = replace(_policy(), session_root=str(tmp_path)).validate(
        SandboxSpec(
            image="oc8-runtime:1",
            labels={RUN_LABEL: RUN},
            mounts=[
                BindMount(str(session), "/workspace", readonly=False),
                BindMount(str(session / "agent"), "/workspace/agent", readonly=False),
                BindMount(str(session / "agent/CLAUDE.md"), "/etc/agent/x.md", readonly=True),
                BindMount(f"{tmp_path}/{RUN}", "/data", readonly=False),
            ],
        )
    )
    assert [m.readonly for m in normalized.mounts] == [False, False, True, False]


def test_a_mount_belongs_to_the_run_the_sandbox_is_for(tmp_path: Path) -> None:
    _folder_of_a_run(tmp_path)
    _folder_of_a_run(tmp_path, OTHER)
    for source, run in (
        (f"sessions/an-agent/{OTHER}", RUN),
        (f"sessions/an-agent/{RUN}/../{OTHER}", RUN),
        ("sessions/an-agent", RUN),
        ("", RUN),
        (f"sessions/an-agent/{RUN}", None),
        (f"sessions/an-agent/{RUN}", ""),
    ):
        with pytest.raises(SandboxError, match="mount"):
            _asks(tmp_path, source, run=run)


@pytest.mark.parametrize("swapped", ["", "agent", "agent/CLAUDE.md"])
def test_a_mount_leads_through_no_link(tmp_path: Path, swapped: str) -> None:
    """A container of an earlier leg that still runs can put one there, and Docker would
    follow it on the host. Not even to a folder below the session root."""
    session = _folder_of_a_run(tmp_path)
    theirs = _folder_of_a_run(tmp_path, OTHER)
    ours = session / swapped
    ours.rename(tmp_path / "away")
    ours.symlink_to(theirs / swapped)
    with pytest.raises(SandboxError, match="link"):
        _asks(tmp_path, f"sessions/an-agent/{RUN}/agent/CLAUDE.md")


def test_a_mount_that_is_not_there_or_is_a_pipe_is_refused(tmp_path: Path) -> None:
    session = _folder_of_a_run(tmp_path)
    os.mkfifo(session / "pipe")
    for name in ("claude-home", "pipe"):
        with pytest.raises(SandboxError, match="mount"):
            _asks(tmp_path, f"sessions/an-agent/{RUN}/{name}")


def test_default_policy_allows_the_three_cli_runtime_images_on_the_agent_network() -> None:
    """The wiring, not the class: the images live in Settings, the policy must see them."""
    settings = get_settings()
    policy = _default_policy()
    images = [
        settings.claude_code_agent_image,
        settings.codex_agent_image,
        settings.opencode_agent_image,
    ]
    for image in images:
        assert image in policy.allowed_images
        # Networked as well: a disabled network leaves the harness unable to
        # reach oc8's /llm and /mcp gateways.
        normalized = policy.validate(
            SandboxSpec(
                image=image,
                network_disabled=False,
                network=settings.agent_runtime_network,
            )
        )
        assert normalized.image == image


def test_default_policy_still_refuses_an_unlisted_image() -> None:
    with pytest.raises(SandboxError, match="image"):
        _default_policy().validate(SandboxSpec(image="attacker:latest"))


def test_default_policy_allows_an_image_a_runtime_capa_declares(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "oc8.runtime.images.declared_runtime_images",
        lambda paths=None: {"registry.example/custom-runtime:1"},
    )
    settings = get_settings()
    policy = _default_policy()
    assert "registry.example/custom-runtime:1" in policy.allowed_images
    normalized = policy.validate(
        SandboxSpec(
            image="registry.example/custom-runtime:1",
            network_disabled=False,
            network=settings.agent_runtime_network,
        )
    )
    assert normalized.image == "registry.example/custom-runtime:1"
    with pytest.raises(SandboxError, match="image"):
        policy.validate(SandboxSpec(image="attacker:latest"))


def test_policy_forces_dropped_capabilities_and_rejects_excessive_resources() -> None:
    normalized = _policy().validate(
        SandboxSpec(
            image="oc8-runtime:1", cap_drop=[], mem_limit="512m", pids_limit=32, cpu_limit=0.5
        )
    )
    assert normalized.cap_drop == ["ALL"]

    with pytest.raises(SandboxError, match="memory"):
        _policy().validate(SandboxSpec(image="oc8-runtime:1", mem_limit="3g"))


def _scratch_policy() -> ProvisionerPolicy:
    return ProvisionerPolicy(
        allowed_images={"oc8-runtime:1"},
        agent_network="oc8_agents",
        session_root="/var/lib/oc8/sessions",
        platform_mounts={},
        max_scratch_mb=1024,
    )


def test_scratch_dirs_must_be_clean_absolute_paths_within_the_budget() -> None:
    from oc8.sandbox.types import ScratchDir

    policy = _scratch_policy()
    ok = SandboxSpec(
        image="oc8-runtime:1",
        scratch=(ScratchDir("/workspace", 512), ScratchDir("/home/agent", 512)),
    )
    assert policy.validate(ok).scratch == ok.scratch

    for bad in (
        (ScratchDir("workspace", 8),),
        (ScratchDir("/", 8),),
        (ScratchDir("/workspace/../etc", 8),),
        (ScratchDir("/workspace", 0),),
        (ScratchDir("/workspace", 8), ScratchDir("/workspace", 8)),
        (ScratchDir("/workspace", 1000), ScratchDir("/home/agent", 100)),
    ):
        with pytest.raises(SandboxError):
            policy.validate(SandboxSpec(image="oc8-runtime:1", scratch=bad))


def test_a_lifetime_must_be_positive() -> None:
    with pytest.raises(SandboxError):
        _scratch_policy().validate(SandboxSpec(image="oc8-runtime:1", max_lifetime_s=0))


@pytest.mark.parametrize(
    "path",
    [
        "/etc",
        "/etc/x",
        "/usr",
        "/usr/local/x",
        "/bin",
        "/sbin",
        "/lib",
        "/lib64/x",
        "/libexec",
        "/proc",
        "/sys",
        "/dev",
        "/dev/shm",
    ],
)
def test_scratch_over_a_system_path_is_rejected(path: str) -> None:
    from oc8.sandbox.types import ScratchDir

    with pytest.raises(SandboxError, match="scratch"):
        _scratch_policy().validate(
            SandboxSpec(image="oc8-runtime:1", scratch=(ScratchDir(path, 8),))
        )


def test_scratch_near_a_system_path_is_fine() -> None:
    from oc8.sandbox.types import ScratchDir

    spec = SandboxSpec(
        image="oc8-runtime:1",
        scratch=(ScratchDir("/etcetera", 8), ScratchDir("/home/user", 8), ScratchDir("/devx", 8)),
    )
    assert _scratch_policy().validate(spec).scratch == spec.scratch


def test_read_only_cannot_be_combined_with_seed_or_scratch() -> None:
    from oc8.sandbox.types import ScratchDir

    for extra in ({"seed": b"tar"}, {"scratch": (ScratchDir("/w", 8),)}):
        with pytest.raises(SandboxError, match="read_only"):
            _scratch_policy().validate(
                SandboxSpec(image="oc8-runtime:1", read_only=True, **extra)  # type: ignore[arg-type]
            )
