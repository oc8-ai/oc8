from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from oc8.capas.manifest import ToolPackConnection


def test_connection_declares_a_credential_type_and_env_mapping() -> None:
    conn = ToolPackConnection.model_validate(
        {
            "key": "default",
            "name": "Odoo",
            "server_url": "stdio://odoo_mcp",
            "credential_type": "odoo_login",
            "credential_env_fields": {"ODOO_URL": "base_url", "ODOO_USER": "username"},
        }
    )
    assert conn.credential_type == "odoo_login"
    assert conn.credential_env_fields == {"ODOO_URL": "base_url", "ODOO_USER": "username"}


def test_connection_without_credential_type_defaults_empty() -> None:
    conn = ToolPackConnection.model_validate(
        {"key": "default", "name": "Legacy", "server_url": "stdio://x"}
    )
    assert conn.credential_type == ""
    assert conn.credential_env_fields == {}


def _own_launch(**changes: Any) -> ToolPackConnection:
    return ToolPackConnection.model_validate(
        {
            "name": "Example",
            "server_url": "",
            "credential_type": "example_login",
            "credential_env_fields": {"EXAMPLE_WAY": "way"},
            "credential_launch_values": {"way": ["new"]},
            "config": {"command": "python", "args": ["-m", "example"]},
            **changes,
        }
    )


def test_a_connection_can_keep_login_values_for_its_own_launch() -> None:
    assert _own_launch().credential_launch_values == {"way": ["new"]}


@pytest.mark.parametrize(
    "changes",
    [
        {"credential_launch_values": {"other": ["new"]}},
        {"credential_launch_values": {"way": []}},
        {"credential_launch_values": {"way": [""]}},
        {"config": {"command": "python"}},
        {"transport": "http"},
    ],
)
def test_launch_values_that_could_never_be_checked_are_refused(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError, match="credential_launch_values"):
        _own_launch(**changes)
