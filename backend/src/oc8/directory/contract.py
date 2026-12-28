"""What a capa hands over of the company's directory (`add_directory_source`).

`Directory.people` says everybody who works there now, once each, and ends. Core takes
what came for the whole, so whoever cannot read all of it raises: `ScopeMissing` when the
organisation has to grant something, `LoginRefused`, `Busy` with the pause asked for, or
anything else, which is tried again. What an error says is not kept: name nobody in it.

Leave out guests and accounts that are switched off. Nothing but these fields is handed
over, and no e-mail address in any of them. No transaction is open while a capa is asked."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Protocol


@dataclass(frozen=True)
class DirectoryLogin:
    """The organisation's own login."""

    access_token: str = field(repr=False)


@dataclass(frozen=True)
class Person:
    #: As the login of that person names them (`provider_metadata["subject"]`): alone by
    #: it an entry is linked to a member of oc8.
    subject: str
    name: str = field(repr=False)
    department: str | None = field(default=None, repr=False)
    job_title: str | None = field(default=None, repr=False)


class Directory(Protocol):
    def people(self, login: DirectoryLogin) -> AsyncIterator[Person]: ...


@dataclass(frozen=True)
class RegisteredDirectory:
    source: Directory
    #: What the capa's setup asks for, and its app login is made of.
    credential_type: str
