"""The render's LibreOffice profile carries the office skills' hardened
settings, unchanged. Core keeps its own copy (it never imports from
`office-skills/`); this reads the skills' `soffice.py` as text, without
running it, and compares."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from oc8.previews.profile import (
    HARDENED_SETTINGS,
    RENDER_ONLY_SETTINGS,
    registry_modifications,
)

_REPO = Path(__file__).resolve().parents[3]
_SKILL_COPIES = sorted((_REPO / "office-skills").glob("*/scripts/office/soffice.py"))


def _skill_settings(path: Path) -> tuple[tuple[str, str, str, str], ...]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == "HARDENED_SETTINGS"
        ):
            value = ast.literal_eval(node.value)
            return tuple(tuple(item) for item in value)
    raise AssertionError(f"{path} has no HARDENED_SETTINGS")


def test_the_skills_are_there_to_compare_with() -> None:
    assert len(_SKILL_COPIES) >= 4, _SKILL_COPIES


@pytest.mark.parametrize("path", _SKILL_COPIES, ids=lambda p: p.parts[-4])
def test_the_render_profile_holds_the_skills_hardened_settings(path: Path) -> None:
    assert _skill_settings(path) == HARDENED_SETTINGS


def test_the_profile_names_every_setting_once() -> None:
    xml = registry_modifications()
    for path, name, _kind, value in (*HARDENED_SETTINGS, *RENDER_ONLY_SETTINGS):
        line = (
            f'<item oor:path="{path}"><prop oor:name="{name}" oor:op="fuse">'
            f"<value>{value}</value></prop></item>"
        )
        assert xml.count(line) == 1, line
    assert xml.rstrip().endswith("</oor:items>")


def test_the_proxy_leads_nowhere_and_no_macro_runs() -> None:
    settings = {(p, n): v for p, n, _k, v in (*HARDENED_SETTINGS, *RENDER_ONLY_SETTINGS)}
    inet = "/org.openoffice.Inet/Settings"
    assert settings[(inet, "ooInetProxyType")] == "2"
    for proto in ("HTTP", "HTTPS", "FTP"):
        assert settings[(inet, f"ooInet{proto}ProxyName")] == "127.0.0.1"
        assert settings[(inet, f"ooInet{proto}ProxyPort")] == "9"
    assert settings[(inet, "ooInetNoProxy")] == ""
    assert settings[("/org.openoffice.Office.Calc/Content/Update", "Link")] == "1"
    assert settings[("/org.openoffice.Office.Writer/Content/Update", "Link")] == "0"
    scripting = "/org.openoffice.Office.Common/Security/Scripting"
    assert settings[(scripting, "DisableActiveContent")] == "true"
    assert settings[(scripting, "MacroSecurityLevel")] == "3"
    assert settings[(scripting, "DisableMacrosExecution")] == "true"
