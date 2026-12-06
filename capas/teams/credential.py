"""The connection test for a `teams_agent_bot` login: mint a Bot Framework
token and a Microsoft Graph token with the app id, client secret and tenant,
and send nothing.

Runs in the core process. The API work is `mcp_bridge/api.py`, loaded by path
under a name of its own for the reason `events/source.py` gives. Microsoft's
sign-in host is fixed, so there is no address a person typed to check.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

from oc8.credentials.errors import CredentialCheckFailed

_MODULE = "oc8_capa_teams_api"


def _load_api() -> ModuleType:
    loaded = sys.modules.get(_MODULE)
    if loaded is not None:
        return loaded
    path = Path(__file__).resolve().parent / "mcp_bridge" / "api.py"
    spec = importlib.util.spec_from_file_location(_MODULE, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[_MODULE] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        del sys.modules[_MODULE]
        raise
    return module


async def validate_teams_bot(values: dict[str, str]) -> str:
    """Passes when both tokens can be minted, and names the app: core shows
    that beside the passed check."""
    api = _load_api()
    try:
        async with api.Client.from_fields(values) as client:
            app_id: str = await api.check_login(client)
            return f"Bot {app_id}"
    except api.TeamsError as exc:
        raise CredentialCheckFailed(str(exc), reason=exc.reason) from None
