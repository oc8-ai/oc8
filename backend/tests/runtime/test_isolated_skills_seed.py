"""The isolated runtime puts an agent's assigned skills' own files (their
references/, assets/ and scripts/) into the run container under `/skills`,
read-only, so the agent's shell can run a skill's scripts -- not only read
them through read_reference_file."""

from __future__ import annotations

import io
import logging
import tarfile
import types
import uuid
from pathlib import Path
from typing import Any

import pytest

from oc8 import models as m
from oc8.runtime.isolated import DockerIsolatedRuntime
from oc8.skills.runtime import LoadedSkill
from oc8.skills.schema import parse_definition
from tests.conftest import AppSessionFactory
from tests.runtime.test_isolated_runtime_workspace import _agent_and_run, _SpyDriver

pytestmark = pytest.mark.asyncio


def _skill(name: str, reference_root: str | None) -> LoadedSkill:
    return LoadedSkill(
        skill_id=uuid.uuid4(),
        skill_version_id=uuid.uuid4(),
        name=name,
        description="d",
        tool_name=f"skill_{name.lower()}",
        definition=parse_definition(
            {
                "oc8_skill": 1,
                "id": "sk-x",
                "version": "1.0.0",
                "instruction": "Do the thing.",
                "requires": {"tools": [], "kbs": []},
                "guardrails": [],
                "reference_root": reference_root,
            }
        ),
        creator_id=None,
    )


def _capa(tmp_path: Path) -> Path:
    folder = tmp_path / "docs_capa"
    for name, payload in (("slides", b"print('slides')\n"), ("sheets", b"x" * 64)):
        skill = folder / "skills" / name
        (skill / "scripts").mkdir(parents=True)
        (skill / "references").mkdir()
        (skill / "scripts" / "a.py").write_bytes(payload)
        (skill / "references" / "r.md").write_text("read me\n")
        (skill / "SKILL.md").write_text("# skill\n")
    return folder


async def _run(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    skills: list[LoadedSkill],
    folder: Path | None = None,
) -> tuple[_SpyDriver, dict[str, Any]]:
    tenant = uuid.uuid4()
    agent_id, run_id = await _agent_and_run(app_session, tenant)
    driver = _SpyDriver()
    monkeypatch.setattr("oc8.runtime.isolated.get_sandbox_driver", lambda: driver)

    async def _load(
        db: Any, *, agent: Any, tenant_id: Any, pinned: Any = None
    ) -> list[LoadedSkill]:
        return skills

    monkeypatch.setattr("oc8.runtime.isolated.load_assigned_skills", _load)
    if folder is not None:
        plugin = types.SimpleNamespace(valid=True, path=str(folder))
        monkeypatch.setattr("oc8.skills.files.find_plugin", lambda name: plugin)

    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        await DockerIsolatedRuntime().execute(
            db, agent=agent, task_text="mach folien", tenant_id=tenant, run_id=run_id
        )
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        ctx = dict(run.context)
    return driver, ctx


def _members(seed: bytes | None) -> dict[str, tarfile.TarInfo]:
    assert seed is not None
    with tarfile.open(fileobj=io.BytesIO(seed)) as tar:
        return {info.name: info for info in tar.getmembers()}


async def test_isolated_spec_seeds_assigned_skills_under_skills(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    folder = _capa(tmp_path)
    slides = _skill("Slides", "docs_capa/skills/slides")

    driver, ctx = await _run(app_session, monkeypatch, [slides], folder)

    spec = driver.spec
    assert [d.path for d in spec.scratch] == ["/workspace", "/skills"]
    members = _members(spec.seed)
    assert members["skills/slides/scripts/a.py"].mode == 0o555
    assert members["skills/slides/references/r.md"].mode == 0o444
    assert members["skills/slides"].mode == 0o555
    assert members["skills"].mode == 0o555
    assert members["skills/slides/scripts/a.py"].uid == 0
    # Only the three subdirs, never the skill's own manifest or anything else.
    assert "skills/slides/SKILL.md" not in members
    # The run remembers where each seeded skill's files are, for the prompt.
    assert ctx["skill_files"] == {str(slides.skill_version_id): "/skills/slides"}


async def test_two_skills_in_one_folder_each_read_the_path_of_their_own_files(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Two copies of one skill (both capas, or an explicit import beside the
    auto one) want /skills/slides; the second lands in /skills/slides_2, and
    its procedure must name that folder -- where ITS files are."""
    from dataclasses import replace

    from oc8.skills.runtime import instruction_block

    folder = _capa(tmp_path)
    first, second = (
        replace(
            s,
            definition=replace(s.definition, instruction="Run /skills/slides/scripts/a.py."),
        )
        for s in (_skill("Slides", "a/skills/slides"), _skill("Slides B", "b/skills/slides"))
    )

    driver, ctx = await _run(app_session, monkeypatch, [first, second], folder)

    members = _members(driver.spec.seed)
    for skill in (first, second):
        path = ctx["skill_files"][str(skill.skill_version_id)]
        block = instruction_block(skill, files_path=path)
        assert f"Run {path}/scripts/a.py." in block
        assert f"{path.lstrip('/')}/scripts/a.py" in members
    assert ctx["skill_files"][str(second.skill_version_id)] == "/skills/slides_2"


async def test_isolated_spec_unchanged_without_skill_files(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A skill with no files of its own (no reference_root) seeds nothing.
    driver, ctx = await _run(app_session, monkeypatch, [_skill("Plain", None)])

    assert [d.path for d in driver.spec.scratch] == ["/workspace"]
    assert driver.spec.seed is None
    assert "skill_files" not in ctx


async def test_an_oversized_skill_is_left_out_and_others_are_seeded(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    folder = _capa(tmp_path)
    slides = _skill("Slides", "docs_capa/skills/slides")
    sheets = _skill("Sheets", "docs_capa/skills/sheets")
    # slides is 16 + 8 bytes, sheets 64 + 8: only slides fits.
    monkeypatch.setattr("oc8.runtime.isolated.MAX_SKILL_BUNDLE_BYTES", 40)

    with caplog.at_level(logging.WARNING, logger="oc8.runtime.isolated"):
        driver, ctx = await _run(app_session, monkeypatch, [sheets, slides], folder)

    members = _members(driver.spec.seed)
    assert "skills/slides/scripts/a.py" in members
    assert not any(n.startswith("skills/sheets") for n in members)
    assert ctx["skill_files"] == {str(slides.skill_version_id): "/skills/slides"}
    assert any("Sheets" in r.getMessage() and "72" in r.getMessage() for r in caplog.records)


async def test_a_skill_whose_files_cannot_be_read_does_not_fail_the_run(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The capa is not installed here: the skill is left out, the run goes on.
    monkeypatch.setattr("oc8.skills.files.find_plugin", lambda name: None)
    driver, ctx = await _run(app_session, monkeypatch, [_skill("Slides", "gone/skills/slides")])

    assert [d.path for d in driver.spec.scratch] == ["/workspace"]
    assert "skill_files" not in ctx


async def test_one_seed_carries_the_workspace_and_the_skills(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from oc8.config import get_settings
    from oc8.runtime.isolated import _seed

    monkeypatch.setattr(get_settings(), "sandbox_user", "1000:1000")
    members = _members(_seed({"notes/a.txt": b"n"}, {"slides/scripts/a.py": b"p"}))

    # Owned by the shell's user: the workspace keeps the modes it always had;
    # skills are read-only.
    assert members["workspace"].uid == 1000
    assert members["workspace"].mode == 0o700
    assert members["workspace/notes/a.txt"].mode == 0o600
    assert members["skills/slides/scripts/a.py"].mode == 0o555


@pytest.mark.parametrize("skills", [{}, {"slides/scripts/a.py": b"p"}])
async def test_without_a_sandbox_user_the_image_user_can_use_the_workspace(
    monkeypatch: pytest.MonkeyPatch, skills: dict[str, bytes]
) -> None:
    """No `sandbox_user` (the shipped default): the seed is root-owned, and
    the image's own non-root user (uid 1000) must still enter the workspace
    and write to it -- with or without skills in the same seed."""
    from oc8.config import get_settings
    from oc8.runtime.isolated import _seed

    monkeypatch.setattr(get_settings(), "sandbox_user", "")
    seed = _seed({"input/a.xlsx": b"x", "notes.txt": b"n"}, skills)
    assert seed is not None
    members = _members(seed)

    assert members["workspace"].uid == 0
    for name in ("workspace", "workspace/input"):
        assert members[name].mode == 0o1777
    for name in ("workspace/input/a.xlsx", "workspace/notes.txt"):
        assert members[name].mode == 0o666
    # Skills stay read-only either way.
    if skills:
        assert members["skills"].mode == 0o555
        assert members["skills/slides/scripts/a.py"].mode == 0o555


def test_the_prompt_names_the_path_only_for_a_seeded_skill() -> None:
    from oc8.api.v1.internal_agent import _skill_files_path

    seeded, left_out = _skill("Slides", "c/skills/slides"), _skill("Sheets", "c/skills/sheets")
    ctx = {"skill_files": {str(seeded.skill_version_id): "/skills/slides"}}

    assert _skill_files_path(ctx, seeded) == "/skills/slides"
    assert _skill_files_path(ctx, left_out) is None
    assert _skill_files_path({}, seeded) is None
