"""The Teams app package: `manifest.json` filled in for one bot, asking for
the resource-specific consent the read tools need, and zipped with the two
icons Teams wants (`python -m setup.manifest.build`)."""

from __future__ import annotations

import io
import json
import sys
import zipfile
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import pytest

from .conftest import APP_ID

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
RSC = {
    "ChannelMessage.Read.Group",
    "ChatMessage.Read.Chat",
    "ChannelSettings.Read.Group",
    "File.Read.Group",
}


def _evict() -> None:
    """Drop the generic `setup` package on both sides of the import."""
    for name in [n for n in sys.modules if n == "setup" or n.startswith("setup.")]:
        del sys.modules[name]


@pytest.fixture
def teams_build() -> Iterator[ModuleType]:
    """The builder, imported from the capa's folder and dropped again."""

    _evict()
    sys.path.insert(0, str(PLUGIN_ROOT))
    try:
        from setup.manifest import build
    finally:
        sys.path.remove(str(PLUGIN_ROOT))
        _evict()
    yield build


def test_the_app_manifest_asks_for_rsc_and_names_the_bot(teams_build: ModuleType) -> None:
    filled = teams_build.manifest(APP_ID, "https://oc8.example.com/some/path")
    assert float(filled["manifestVersion"]) >= 1.17
    assert filled["id"] == APP_ID
    (bot,) = filled["bots"]
    assert bot["botId"] == APP_ID
    assert sorted(bot["scopes"]) == ["groupChat", "personal", "team"]
    assert filled["webApplicationInfo"]["id"] == APP_ID
    granted = {
        p["name"]
        for p in filled["authorization"]["permissions"]["resourceSpecific"]
        if p["type"] == "Application"
    }
    # Exactly what the tools use: messages, channel names, the files folder.
    assert granted == RSC
    assert filled["validDomains"] == ["oc8.example.com"]
    assert "{{" not in json.dumps(filled)


def test_the_package_is_a_zip_with_the_manifest_and_icons(
    teams_build: ModuleType, tmp_path: Path
) -> None:
    organisation = "12345678-1234-1234-1234-123456789abc"
    code = teams_build.main(
        [
            "--app-id",
            APP_ID,
            "--base-url",
            "https://oc8.example.com",
            "--organisation",
            organisation,
            "--out",
            str(tmp_path),
        ]
    )
    assert code == 0
    archive = zipfile.ZipFile(io.BytesIO((tmp_path / f"oc8-teams-{APP_ID}.zip").read_bytes()))
    assert sorted(archive.namelist()) == ["color.png", "manifest.json", "outline.png"]
    assert json.loads(archive.read("manifest.json"))["bots"][0]["botId"] == APP_ID
    for name, size in (("color.png", 192), ("outline.png", 32)):
        png = archive.read(name)
        assert png[:8] == b"\x89PNG\r\n\x1a\n"
        assert int.from_bytes(png[16:20], "big") == int.from_bytes(png[20:24], "big") == size
    assert teams_build.endpoint("https://oc8.example.com/", organisation) == (
        f"https://oc8.example.com/api/v1/events/teams/webhook/{organisation}"
    )
    # Only the host name: no user info or port from the address given.
    assert teams_build.endpoint("https://user:pw@oc8.example.com:8443/x", organisation) == (
        f"https://oc8.example.com/api/v1/events/teams/webhook/{organisation}"
    )
    # The icons kept in the folder are the ones the builder draws.
    folder = PLUGIN_ROOT / "setup" / "manifest"
    assert (folder / "color.png").read_bytes() == archive.read("color.png")
    assert (folder / "outline.png").read_bytes() == archive.read("outline.png")


@pytest.mark.parametrize(
    ("app_id", "url"),
    [("not-a-guid", "https://oc8.example.com"), (APP_ID, "http://oc8.example.com")],
)
def test_the_package_refuses_a_bad_app_id_or_address(
    teams_build: ModuleType, app_id: str, url: str
) -> None:
    with pytest.raises(ValueError):
        teams_build.manifest(app_id, url)
