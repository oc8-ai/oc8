"""What docker-compose.yml tells the capa and the provisioner about nanoclaw's mounts. They
read the same environment in two processes: a name only one of them knows refuses each run."""

from __future__ import annotations

import re
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from oc8.runtime_provisioner.app import _default_policy
from oc8.sandbox.reaper import RUN_LABEL
from oc8.sandbox.types import SandboxError, SandboxSpec

REPO_ROOT = Path(__file__).resolve().parents[3]
CAPA = REPO_ROOT / "capas" / "nanoclaw_runtime"
NAMES = {
    "OC8_NANOCLAW_RUNNER_SRC": "OC8_NANOCLAW_RUNNER_ROOT",
    "OC8_NANOCLAW_SKILLS_SRC": "OC8_NANOCLAW_SKILLS_ROOT",
    "OC8_NANOCLAW_BRIDGE_SRC": "OC8_NANOCLAW_BRIDGE_PATH",
}


def _evict() -> None:
    for name in [n for n in sys.modules if n == "runtime" or n.startswith("runtime.")]:
        del sys.modules[name]


@pytest.fixture
def session(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """The capa's own module, and nothing of the test machine's environment."""
    for name in [*NAMES, *NAMES.values()]:
        monkeypatch.delenv(name, raising=False)
    _evict()
    monkeypatch.syspath_prepend(str(CAPA))
    from runtime import session as module

    yield module
    _evict()


def _environment(service: str) -> dict[str, str]:
    """What compose hands the service with an empty .env."""
    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    environment = compose["services"][service]["environment"]
    default = re.compile(r"\$\{\w+:-([^{}]*)\}")
    return {name: default.sub(r"\1", str(value)) for name, value in environment.items()}


def _spec(session: Any) -> SandboxSpec:
    root, agent, run = "/var/lib/oc8/sessions", uuid.uuid4(), uuid.uuid4()
    return SandboxSpec(
        image=session.agent_image(),
        labels={RUN_LABEL: str(run)},
        mounts=[
            *session.session_mounts_for(root, agent_id=agent, run_id=run),
            *session.platform_mounts(
                runner_src=session.runner_src(),
                skills_src=session.skills_src(),
                bridge_path=session.bridge_src(),
                group=session.group_dir(root, agent, run),
                claude_home=session.claude_home_dir(root, agent, run),
            ),
        ],
    )


@pytest.mark.parametrize("asks", ["backend", "worker"])
def test_the_provisioner_lets_the_capas_own_mounts_through(
    session: Any, monkeypatch: pytest.MonkeyPatch, asks: str
) -> None:
    theirs, ours = _environment(asks), _environment("runtime-provisioner")
    names = [n for n in theirs if n.startswith("OC8_NANOCLAW_")]
    assert set(NAMES) <= set(names)
    for name in names:
        monkeypatch.setenv(name, theirs[name])
    spec = _spec(session)
    for name in names:
        monkeypatch.setenv(name, ours[name])
    assert _default_policy().validate(spec).mounts == spec.mounts


@pytest.mark.parametrize("old", NAMES.values())
def test_an_installation_that_sets_the_old_names_goes_on(
    session: Any, monkeypatch: pytest.MonkeyPatch, old: str
) -> None:
    current = {name: value for value, name in NAMES.items()}[old]
    for name in NAMES:
        monkeypatch.setenv(name, f"/srv/{name}")
    spec = _spec(session)
    monkeypatch.setenv(old, f"/srv/{current}/")
    assert _default_policy().validate(spec), "both, and the same"
    monkeypatch.delenv(current)
    assert _default_policy().validate(spec), "only the old one"
    monkeypatch.setenv(current, "")
    assert _default_policy().validate(spec), "the new one empty"
    monkeypatch.setenv(current, "/srv/elsewhere")
    with pytest.raises(ValueError, match=f"{current}.*{old}"):
        _default_policy()


def test_nothing_is_allowed_that_nobody_set(session: Any) -> None:
    with pytest.raises(SandboxError, match="mount"):
        _default_policy().validate(_spec(session))
