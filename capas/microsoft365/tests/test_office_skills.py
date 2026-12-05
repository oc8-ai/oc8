"""The Word, Excel, PowerPoint and PDF skills this capa ships.

They are copies of the shared source in `office-skills/` at the repository
root, written by `scripts/sync_office_skills.py`; these tests pin the copy to
the source, and the skills to what an isolated run can seed and use.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import oc8.agent  # noqa: F401  (skills.runtime needs the agent package first)
from oc8.capas.discovery import discover_plugins, find_plugin
from oc8.capas.manifest import Manifest, SkillTemplateSpec, parse_manifest
from oc8.runtime.isolated import MAX_SKILL_BUNDLE_BYTES, SKILLS_SCRATCH_MB
from oc8.skills.files import skill_files
from oc8.skills.runtime import LoadedSkill
from oc8.skills.schema import parse_definition

CAPA = "microsoft365"
PLUGIN_ROOT = Path(__file__).resolve().parents[1]
CAPAS_ROOT = PLUGIN_ROOT.parent
REPO_ROOT = CAPAS_ROOT.parent
SOURCE = REPO_ROOT / "office-skills"
SYNC = REPO_ROOT / "scripts" / "sync_office_skills.py"
SKILLS = {
    "docx": "Word documents (Microsoft 365)",
    "pptx": "PowerPoint decks (Microsoft 365)",
    "xlsx": "Excel workbooks (Microsoft 365)",
    "pdf": "PDF files (Microsoft 365)",
}
#: The capa's own skill beside the shared ones: fetch a file from the drive,
#: hand it to a document skill, put the result back.
FILES_SKILL = ("onedrive-files", "Work on a OneDrive or SharePoint file")
FILES_TOOLS = [
    "files_search",
    "files_list",
    "files_download",
    "files_upload",
    "files_update_content",
    "powerpoint_replace_file",
]
PINNED = "6e83444ffacecd38b93d1be8381967de84a427f6"


def _manifest() -> Manifest:
    found = find_plugin(CAPA, [str(CAPAS_ROOT)])
    assert found is not None and found.valid, found and found.error
    assert found.manifest is not None
    return parse_manifest(found.manifest)


def _office_skills() -> dict[str, SkillTemplateSpec]:
    manifest = _manifest()
    assert manifest.skill_pack is not None
    by_name = {skill.name: skill for skill in manifest.skill_pack.skills}
    return {slug: by_name[name] for slug, name in SKILLS.items() if name in by_name}


def _sync(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SYNC), *args], capture_output=True, text=True, check=False
    )


def test_the_office_skills_match_the_shared_source() -> None:
    result = _sync("--check")
    assert result.returncode == 0, result.stdout + result.stderr


def test_the_check_names_a_copy_that_drifted(tmp_path: Path) -> None:
    shutil.copytree(SOURCE, tmp_path / "office-skills")
    for capa in ("microsoft365", "google_workspace"):
        shutil.copytree(CAPAS_ROOT / capa / "skills", tmp_path / "capas" / capa / "skills")
    skills = tmp_path / "capas" / CAPA / "skills"
    (skills / "xlsx" / "scripts" / "recalc.py").write_text("# edited by hand\n")
    (skills / "pdf" / "scripts" / "left_over.py").write_text("print('stale')\n")
    (skills / "pptx" / "scripts" / "render_check.py").chmod(0o644)

    result = _sync("--check", "--repo-root", str(tmp_path))

    assert result.returncode == 1
    for path in (
        "xlsx/scripts/recalc.py",
        "pdf/scripts/left_over.py",
        "pptx/scripts/render_check.py",
    ):
        assert f"capas/{CAPA}/skills/{path}" in result.stdout


def test_the_capa_ships_the_four_document_skills() -> None:
    skills = _office_skills()
    assert sorted(skills) == sorted(SKILLS)
    for slug, skill in skills.items():
        assert skill.category == "documents"
        assert skill.requires_tools == [CAPA]
        assert skill.auto_assign
        assert skill.source_id == f"office-skills/{slug}"
        assert skill.guardrails
        assert skill.reference_root == f"skills/{slug}"
        assert 0 < len(skill.description) <= 1024
        assert "{{" not in skill.name + skill.description + skill.instruction
        # Everything the run needs is in the office image; it has no internet.
        assert "pip install" not in skill.instruction
        assert "npm install" not in skill.instruction
        assert f"/skills/{slug}/" in skill.instruction
        assert "/workspace/output/" in skill.instruction


def _loaded(slug: str) -> LoadedSkill:
    definition = parse_definition(
        {
            "oc8_skill": 1,
            "id": f"sk-{slug}",
            "version": "1.0.0",
            "instruction": "x",
            "requires": {"tools": [], "kbs": []},
            "guardrails": [],
            "reference_root": f"{CAPA}/skills/{slug}",
        }
    )
    return LoadedSkill(
        skill_id=uuid.uuid4(),
        skill_version_id=uuid.uuid4(),
        name=SKILLS[slug],
        description="d",
        tool_name=f"skill_{slug}",
        definition=definition,
        creator_id=None,
    )


async def test_each_skill_fits_the_bundle_cap() -> None:
    def find(name: str) -> object:
        return find_plugin(name, [str(CAPAS_ROOT)])

    total = 0
    for slug in SKILLS:
        files = await skill_files(None, tenant_id=uuid.uuid4(), skill=_loaded(slug), find=find)
        assert any(rel.startswith("scripts/") for rel in files), slug
        size = sum(len(content) for content in files.values())
        assert size < MAX_SKILL_BUNDLE_BYTES, (slug, size)
        total += size
    assert total < SKILLS_SCRATCH_MB * 1024 * 1024


def test_no_schema_files_are_shipped() -> None:
    for root in (SOURCE, PLUGIN_ROOT / "skills"):
        shipped = [p for p in root.rglob("*") if "schemas" in p.relative_to(root).parts]
        assert not shipped, shipped[:5]
        assert not list(root.rglob("*.xsd"))


def test_every_skill_keeps_its_license_and_notice() -> None:
    for slug in SKILLS:
        folder = PLUGIN_ROOT / "skills" / slug
        assert "Apache License" in (folder / "LICENSE.txt").read_text()
        notice = (folder / "NOTICE").read_text()
        assert "anthropics/skills" in notice
        assert PINNED in notice


#: `soffice` used as a command word -- at the start of a line or code span,
#: or after a shell separator or prompt -- with something after it. A path
#: or wrapper in front (`scripts/office/soffice.py`) does not count, and
#: neither does prose such as `command -v soffice`.
_BARE_SOFFICE = re.compile(r"(?:^|[`;&|(]|\$)\s*(?:\w+=\S*\s+)*soffice(?:\s+[^\s`]|$)")


def test_no_skill_text_starts_libreoffice_without_the_wrapper() -> None:
    for root in (SOURCE, PLUGIN_ROOT / "skills"):
        texts = [*root.glob("*/SKILL.md"), *root.glob("*/references/*.md")]
        assert len(texts) >= len(SKILLS)
        for path in texts:
            for number, line in enumerate(path.read_text().splitlines(), start=1):
                assert not _BARE_SOFFICE.search(line), f"{path}:{number}: {line}"
    for slug in SKILLS:
        assert (PLUGIN_ROOT / "skills" / slug / "scripts" / "office" / "soffice.py").is_file()


def test_the_shared_source_is_not_a_capa() -> None:
    found = {plugin.plugin_id for plugin in discover_plugins([str(CAPAS_ROOT)])}
    assert not found & set(SKILLS)
    assert not (CAPAS_ROOT / "_office_skills").exists()


def test_the_check_leaves_a_capa_s_own_skill_alone(tmp_path: Path) -> None:
    shutil.copytree(SOURCE, tmp_path / "office-skills")
    for capa in ("microsoft365", "google_workspace"):
        shutil.copytree(CAPAS_ROOT / capa / "skills", tmp_path / "capas" / capa / "skills")
    extra = tmp_path / "capas" / CAPA / "skills" / "my-own-skill"
    extra.mkdir()
    (extra / "SKILL.md").write_text("---\nname: Mine\ndescription: d\n---\n\nBody\n")

    checked = _sync("--check", "--repo-root", str(tmp_path))
    assert checked.returncode == 0, checked.stdout + checked.stderr

    written = _sync("--repo-root", str(tmp_path))
    assert written.returncode == 0, written.stdout + written.stderr
    assert (extra / "SKILL.md").is_file()


def test_the_capa_ships_its_files_skill() -> None:
    slug, name = FILES_SKILL
    manifest = _manifest()
    assert manifest.skill_pack is not None
    [skill] = [s for s in manifest.skill_pack.skills if s.name == name]
    # A connection key, as every capa skill names it: the auto-assign check
    # (`authz.pdp.missing_skill_requirements`) looks tools up by connection.
    assert skill.requires_tools == [CAPA]
    assert skill.auto_assign
    assert skill.requires_runtime == ["office"]
    assert skill.category == "documents"
    assert not skill.source_id
    assert skill.guardrails
    assert skill.reference_root == f"skills/{slug}"
    assert 0 < len(skill.description) <= 1024
    for tool in FILES_TOOLS:
        assert tool in skill.instruction, tool
    assert "/workspace/input/" in skill.instruction
    assert "/workspace/output/" in skill.instruction
    assert 'file="/workspace/output/' in skill.instruction
    # Its name must not collide with the other capa's copy or a shared skill.
    assert name not in SKILLS.values()


def test_the_skills_look_at_their_work_when_they_can_see_images() -> None:
    skills = _office_skills()
    pptx = skills["pptx"].instruction
    assert "**Look at it** (only when `view_images` is in your tools)" in pptx
    assert "/skills/pptx/scripts/thumbnail.py" in pptx
    assert "--convert-to pdf --outdir /workspace/tmp /workspace/output/deck.pptx" in pptx
    assert "pdftoppm -r 60" in pptx
    assert "at most 2 rounds" in pptx
    assert "Charts render blank here" in pptx
    assert "You cannot see images here" not in pptx
    for slug in ("docx", "xlsx"):
        text = skills[slug].instruction
        assert "When `view_images` is in your tools" in text, slug
        assert "pdftoppm -r 60 -png -l 2 /workspace/tmp/" in text, slug
