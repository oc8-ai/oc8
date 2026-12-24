"""What the tools need from a way to reach Odoo."""

from __future__ import annotations

from typing import Any, Literal, Protocol, get_args

Operation = Literal["read", "write", "create", "unlink"]
OPERATIONS: tuple[Operation, ...] = get_args(Operation)


class Backend(Protocol):
    """One way to reach Odoo. The tools know nothing else about it.

    `call` returns what the method returned, as Python values: Odoo's `false`
    stays `False`. With `start_by`, a time of `time.monotonic`, it raises
    `OdooNotStarted` instead of sending the request any later. Tools ask
    `check_access` first, which returns when the operation is allowed and
    raises in every other case, also when it could not find out; whoever has
    the list, the module in Odoo or the backend itself, checks it again in
    `call`. `operations` answers the same question for all four at once,
    without raising for a "no". `user_id` is the login's own record in
    `res.users`. `record_url` is where a person opens a record,
    `download_url` where they get a file: `path` is the id of an attachment or
    `model/id/field`.
    `check_sendable` raises for values `call` would refuse to send, so a
    series of writes can be checked beforehand.

    `models_note` is what the person should know about how `models` were chosen.

    `guards_related` says that nothing behind the backend limits the models,
    so a field that shows data of another model has to be closed with it.
    """

    guards_related: bool

    async def call(
        self,
        model: str,
        method: str,
        args: list[Any],
        kwargs: dict[str, Any],
        *,
        write: bool,
        start_by: float | None = None,
    ) -> Any: ...

    async def check_access(self, model: str, operation: Operation) -> None: ...

    async def operations(self, model: str) -> dict[Operation, bool]: ...

    async def models(self) -> list[dict[str, Any]]: ...

    def models_note(self) -> str | None: ...

    async def user_id(self) -> int: ...

    def record_url(self, model: str, record_id: int) -> str: ...

    def download_url(self, path: str) -> str: ...

    async def check_sendable(self, values: Any) -> None: ...

    async def aclose(self) -> None: ...
