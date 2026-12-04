"""The hardened LibreOffice profile a preview render runs with.

A core copy of the profile writer in the office skills
(`office-skills/*/scripts/office/soffice.py`, `harden_profile`): core never
imports from there. `tests/previews/test_profile.py` pins these settings to
the skills' own, so the two cannot drift apart.

All internet access goes to a proxy that does not exist (127.0.0.1:9, with no
host exempt), links in a document are never updated, and active content
(OLE, DDE) and links from untrusted documents are off. On top of the skills'
settings a render also refuses every macro: nobody is there to trust one.
The sandbox has no network at all; this is the second line.
"""

from __future__ import annotations

from xml.sax.saxutils import escape

#: (path, property, type, value) -- the skills' `HARDENED_SETTINGS`, verbatim.
HARDENED_SETTINGS: tuple[tuple[str, str, str, str], ...] = (
    ("/org.openoffice.Inet/Settings", "ooInetProxyType", "int", "2"),
    ("/org.openoffice.Inet/Settings", "ooInetHTTPProxyName", "string", "127.0.0.1"),
    ("/org.openoffice.Inet/Settings", "ooInetHTTPProxyPort", "int", "9"),
    ("/org.openoffice.Inet/Settings", "ooInetHTTPSProxyName", "string", "127.0.0.1"),
    ("/org.openoffice.Inet/Settings", "ooInetHTTPSProxyPort", "int", "9"),
    ("/org.openoffice.Inet/Settings", "ooInetFTPProxyName", "string", "127.0.0.1"),
    ("/org.openoffice.Inet/Settings", "ooInetFTPProxyPort", "int", "9"),
    ("/org.openoffice.Inet/Settings", "ooInetNoProxy", "string", ""),
    ("/org.openoffice.Office.Calc/Content/Update", "Link", "int", "1"),  # never
    ("/org.openoffice.Office.Writer/Content/Update", "Link", "int", "0"),  # never
    (
        "/org.openoffice.Office.Common/Security/Scripting",
        "DisableActiveContent",
        "boolean",
        "true",
    ),
    (
        "/org.openoffice.Office.Common/Security/Scripting",
        "BlockUntrustedRefererLinks",
        "boolean",
        "true",
    ),
)

#: What a render adds: no macro runs, whoever signed it (security level
#: "very high" with no trusted location, and macro execution off).
RENDER_ONLY_SETTINGS: tuple[tuple[str, str, str, str], ...] = (
    ("/org.openoffice.Office.Common/Security/Scripting", "MacroSecurityLevel", "int", "3"),
    (
        "/org.openoffice.Office.Common/Security/Scripting",
        "DisableMacrosExecution",
        "boolean",
        "true",
    ),
)

_REGISTRY_HEAD = (
    '<?xml version="1.0" encoding="UTF-8"?>\n<oor:items '
    'xmlns:oor="http://openoffice.org/2001/registry" '
    'xmlns:xs="http://www.w3.org/2001/XMLSchema" '
    'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">\n'
)


def _item(path: str, name: str, _kind: str, value: str) -> str:
    # The same shape as the skills' `_item`, so the pinning test can look
    # for their lines in ours.
    return (
        f'<item oor:path="{path}"><prop oor:name="{name}" oor:op="fuse">'
        f"<value>{escape(value)}</value></prop></item>\n"
    )


def registry_modifications() -> str:
    """The profile's `user/registrymodifications.xcu`: a fresh profile that
    LibreOffice starts from, with nothing in it but these settings."""
    items = "".join(_item(*s) for s in (*HARDENED_SETTINGS, *RENDER_ONLY_SETTINGS))
    return f"{_REGISTRY_HEAD}{items}</oor:items>\n"
