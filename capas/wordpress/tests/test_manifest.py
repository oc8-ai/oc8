from __future__ import annotations

import sys
import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from oc8.capas.discovery import find_plugin
from oc8.capas.manifest import GuardrailPreset, Manifest, parse_manifest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
PLUGINS_ROOT = PLUGIN_ROOT.parent


def _w(*names: str) -> set[str]:
    return {f"wordpress_{n}" for n in names}


READ = _w(
    "site_info",
    "search",
    "list_posts",
    "get_post",
    "list_media",
    "list_comments",
    "list_terms",
    "list_users",
    "list_menus",
    "list_plugins",
    "list_themes",
    "get_settings",
    "api_get",
)
OUTWARD = [
    "wordpress_publish_post",
    "wordpress_update_published_post",
    "wordpress_reply_comment",
    "wordpress_api_write",
    "wordpress_update_menu_item",
]
IRREVERSIBLE = [
    *OUTWARD[:4],
    *(
        f"wordpress_{n}"
        for n in (
            "create_user",
            "update_user",
            "install_plugin",
            "activate_plugin",
            "deactivate_plugin",
            "activate_theme",
            "update_settings",
            "delete_media",
            "delete_user",
            "delete_plugin",
            "delete_term",
        )
    ),
]
DESTRUCTIVE = [
    f"wordpress_{n}"
    for n in (
        "delete_post",
        "delete_media",
        "delete_comment",
        "delete_term",
        "delete_user",
        "delete_plugin",
        "api_delete",
        "api_write",
    )
]
DRAFT_WORK = _w(
    "create_post",
    "update_post",
    "upload_media",
    "update_media",
    "moderate_comment",
    "create_term",
    "update_term",
)
CONTENT = DRAFT_WORK | _w(
    "publish_post",
    "update_published_post",
    "delete_post",
    "delete_media",
    "reply_comment",
    "delete_comment",
    "delete_term",
)
SITE_ADMIN = _w(
    "create_user",
    "update_user",
    "delete_user",
    "install_plugin",
    "activate_plugin",
    "deactivate_plugin",
    "delete_plugin",
    "activate_theme",
    "update_settings",
    "api_write",
    "api_delete",
)


def _evict() -> None:
    for _stale in [
        n
        for n in sys.modules
        if n in {"connector", "mcp_bridge"} or n.startswith(("connector.", "mcp_bridge."))
    ]:
        del sys.modules[_stale]


@pytest.fixture(autouse=True)
def _plugin_path() -> Iterator[None]:
    _evict()
    sys.path.insert(0, str(PLUGIN_ROOT))
    yield
    sys.path.remove(str(PLUGIN_ROOT))
    _evict()


def _served() -> set[str]:
    from mcp_bridge.__main__ import ALL_TOOLS

    return {t.name for t in ALL_TOOLS}


def _manifest() -> Manifest:
    discovered = find_plugin("wordpress", [str(PLUGINS_ROOT)])
    assert discovered is not None, "wordpress was not discovered"
    assert discovered.valid, f"wordpress manifest is invalid: {discovered.error}"
    assert discovered.manifest is not None
    return parse_manifest(discovered.manifest)


def _connection() -> Any:
    manifest = _manifest()
    assert manifest.tool_pack is not None
    assert len(manifest.tool_pack.connections) == 1
    return manifest.tool_pack.connections[0]


def _preset(key: str) -> GuardrailPreset:
    return next(p for p in _connection().guardrail_presets if p.key == key)


def _reach(preset: GuardrailPreset) -> set[str]:
    """The tools a preset puts within reach, by right and by `only`."""
    scopes = _connection().scopes
    granted = (set(scopes["read"]) if preset.read else set()) | (
        set(scopes["modify"]) if preset.modify else set()
    )
    return granted & set(preset.only) if preset.only else granted


def test_the_core_manifest() -> None:
    manifest = _manifest()
    assert (manifest.name, manifest.label, manifest.type, manifest.trust) == (
        "wordpress",
        "WordPress",
        "tool_pack",
        "first_party",
    )
    assert manifest.version == "1.0.0"
    assert set(manifest.permissions) == {"mcp:connect", "secrets:use"}
    assert manifest.capabilities == ["integration:cms"]
    assert (PLUGIN_ROOT / "icon.svg").is_file()


def test_scopes_cover_every_served_tool_exactly_once() -> None:
    scopes = _connection().scopes
    assert isinstance(scopes, dict)
    read, modify = set(scopes["read"]), set(scopes["modify"])
    assert len(scopes["read"]) == len(read) and len(scopes["modify"]) == len(modify)
    assert not read & modify
    assert read == READ
    assert read | modify == _served()
    assert len(_served()) == 39


def test_outward_irreversible_and_destructive_follow_the_ruling() -> None:
    conn = _connection()
    assert conn.config["outward_tools"] == OUTWARD
    assert conn.config["irreversible_tools"] == IRREVERSIBLE
    assert conn.config["destructive_tools"] == DESTRUCTIVE
    modify = set(conn.scopes["modify"])
    assert set(OUTWARD) | set(IRREVERSIBLE) | set(DESTRUCTIVE) <= modify
    # Drafts stay free to change: only live content is outward.
    assert "wordpress_update_post" not in conn.config["outward_tools"]
    assert "wordpress_create_post" not in conn.config["irreversible_tools"]


def test_the_bridge_launch_matches_the_package_on_disk() -> None:
    manifest = _manifest()
    conn = _connection()
    assert (conn.key, conn.name, conn.transport) == ("primary", "wordpress", "stdio")
    assert conn.config["command"] == "python"
    assert conn.config["args"] == ["-m", "mcp_bridge"]
    assert conn.config["env"]["PYTHONPATH"] == "/app/capas/wordpress"
    assert manifest.setup is not None and manifest.setup.mcp is not None
    assert manifest.setup.mcp.command == conn.config["command"]
    assert manifest.setup.mcp.args == conn.config["args"]
    assert (PLUGIN_ROOT / "mcp_bridge" / "__main__.py").is_file()


def test_the_credential_reaches_the_bridge_env() -> None:
    manifest = _manifest()
    conn = _connection()
    assert conn.credential_type == "wordpress_site"
    assert conn.credential_env_fields == {
        "WP_URL": "url",
        "WP_USERNAME": "username",
        "WP_APP_PASSWORD": "application_password",
    }
    assert manifest.setup is not None and manifest.setup.mcp is not None
    assert manifest.setup.mcp.env_fields == {"WP_URL": "url", "WP_USERNAME": "username"}
    assert manifest.setup.mcp.secret_env_fields == {"WP_APP_PASSWORD": "site"}
    cred = tomllib.loads((PLUGIN_ROOT / "credential_types" / "wordpress_site.toml").read_text())
    assert cred["name"] == "wordpress_site"
    assert cred["validate_entry_point"] == "credential:validate_wordpress_site"
    assert [(f["key"], f["kind"]) for f in cred["fields"]] == [
        ("url", "url"),
        ("username", "text"),
        ("application_password", "password"),
    ]
    assert "Application Passwords" in cred["fields"][2]["help"]


def test_the_setup_form() -> None:
    manifest = _manifest()
    assert manifest.setup is not None
    assert manifest.setup.title == "Set up WordPress"
    assert "https://docs.oc8.ai/user/integrations/wordpress" in manifest.setup.description
    assert "Users → Profile → Application Passwords" in manifest.setup.description
    assert [f.key for f in manifest.setup.fields] == ["department", "site"]
    site = manifest.setup.fields[1]
    assert (site.kind, site.credential_type, site.required) == (
        "credential",
        "wordpress_site",
        True,
    )


def test_four_presets_and_content_drafts_is_recommended() -> None:
    conn = _connection()
    assert {p.key for p in conn.guardrail_presets} == {
        "read_only",
        "content_drafts",
        "editor_with_approval",
        "site_admin_with_approval",
    }
    assert [p.key for p in conn.guardrail_presets if p.recommended] == ["content_drafts"]
    discovered = find_plugin("wordpress", [str(PLUGINS_ROOT)])
    assert discovered is not None
    assert discovered.guardrail_library is None or not discovered.guardrail_library.guardrail


def test_every_preset_names_only_served_tools() -> None:
    served = _served()
    for path in sorted((PLUGIN_ROOT / "guardrails").glob("*.toml")):
        entry = tomllib.loads(path.read_text())
        assert entry["kind"] == "preset", path
        assert entry["key"] == path.stem, path
        assert set(entry.get("only", [])) <= served, path
        assert set(entry.get("approval_actions", [])) <= {"read", "modify"} | served, path


def test_read_only_grants_no_modify_tool() -> None:
    read_only = _preset("read_only")
    assert read_only.modify is False
    assert _reach(read_only) == READ


def test_content_drafts_works_drafts_and_never_administers_the_site() -> None:
    preset = _preset("content_drafts")
    assert preset.recommended is True
    assert _reach(preset) == READ | CONTENT
    assert not _reach(preset) & SITE_ADMIN
    assert "wordpress_update_menu_item" not in _reach(preset)
    # Publishing, live edits, replies and deletes wait for a person, one tool
    # key each; the draft tools beside them do not.
    assert set(preset.approval_actions) == CONTENT - DRAFT_WORK
    assert "modify" not in preset.approval_actions


def test_editor_with_approval_covers_content_and_menus_only() -> None:
    preset = _preset("editor_with_approval")
    assert _reach(preset) == READ | CONTENT | _w("update_menu_item")
    assert preset.approval_actions == ["modify"]


def test_site_admin_with_approval_reaches_every_tool_with_approval() -> None:
    preset = _preset("site_admin_with_approval")
    assert _reach(preset) == _served()
    assert preset.approval_actions == ["modify"]


def test_focus_spec_searches_are_read_tools() -> None:
    focus = _connection().config["focus_spec"]
    assert focus["id_field"] == "id"
    assert focus["title_fields"] == ["title", "name", "slug"]
    assert set(focus["search_tools"]) <= READ
    assert set(focus.get("tool_entities", {})) <= _served()


def test_every_served_tool_has_a_timeline_label() -> None:
    assert set(_connection().tool_labels) == _served()


def test_record_url_links_to_the_wp_admin_edit_screens() -> None:
    from oc8.approvals.record_url import resolve_record_url

    conn = _connection()
    focus = conn.config["focus_spec"]
    assert conn.record_url is not None
    assert set(conn.record_url.models) <= set(focus["labels"])
    assert conn.record_url.base_url_path == ["env", "WP_URL"]
    cfg = {"env": {"WP_URL": "https://blog.example.org"}}
    expected = {
        ("post", "7"): "https://blog.example.org/wp-admin/post.php?post=7&action=edit",
        ("media", "9"): "https://blog.example.org/wp-admin/post.php?post=9&action=edit",
        ("comment", "4"): "https://blog.example.org/wp-admin/comment.php?action=editcomment&c=4",
        ("user", "3"): "https://blog.example.org/wp-admin/user-edit.php?user_id=3",
    }
    for (entity, ref), url in expected.items():
        assert resolve_record_url(conn.record_url, config=cfg, entity=entity, ref=ref) == url


def test_selbststaendig_suggests_approval_for_outward_tools() -> None:
    """Outward ranks above irreversible and destructive, and Selbstständig
    runs outward on its own: these suggestions hold each one for a person."""
    (suggestion,) = _connection().selbststaendig_suggestions
    assert suggestion.state == "approval"
    assert suggestion.tools == OUTWARD
    assert suggestion.reason_en and suggestion.reason_de


def test_every_live_site_change_is_held_beyond_a_plain_write() -> None:
    """A change visitors see at once is outward, irreversible or destructive,
    so no basic setting runs it as an ordinary write. Draft work and the free
    edits the spec allows (media details, terms, moderation) are the rest."""
    conn = _connection()
    flagged = (
        set(conn.config["outward_tools"])
        | set(conn.config["irreversible_tools"])
        | set(conn.config["destructive_tools"])
    )
    plain = set(conn.scopes["modify"]) - flagged
    assert plain == DRAFT_WORK
    assert "wordpress_update_menu_item" in conn.config["outward_tools"]
