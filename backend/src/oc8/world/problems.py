"""Why a source is not read, or cannot be switched on. Codes only: the app has a
text for each (`frontend`), and what a system said itself may quote a record."""

from __future__ import annotations

from typing import Literal

#: Every code there is, in an answer or in `WorldSource.problem`.
Problem = Literal[
    # Not there, for this organisation.
    "unknown_connection",
    "unknown_login",
    "unknown_source",
    # What cannot be chosen.
    "already_on",
    "no_map",
    "personal_login",
    "wrong_login",
    # The system cannot be read.
    "busy",
    "not_connected",
    "not_enabled",
    "place_changed",
    "unreachable",
    "update_required",
    # The login has to be looked at.
    "kind_not_readable",
    "login_incomplete",
    "login_missing",
    "login_refused",
    # The answer is not whole: asked again later.
    "incomplete",
]


class WorldProblem(Exception):
    def __init__(self, code: Problem) -> None:
        super().__init__(code)
        self.code = code
