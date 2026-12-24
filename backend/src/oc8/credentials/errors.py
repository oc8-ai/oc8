"""The one error a credential validator raises on purpose for a person."""

from __future__ import annotations


class CredentialCheckFailed(ValueError):
    """A live check did not pass.

    `detail` is text that is safe to show a person; only a validator (or the
    service itself) that wrote it deliberately sets it. It is None whenever
    the failure came from anywhere else -- a transport error, an HTTP error,
    a parse error, a plain ValueError: that text can carry an upstream
    response body or an internal address, so it is only logged. `reason`
    ("auth" | "unreachable" | "invalid") is the class of failure when known,
    "address_refused" when oc8 does not connect to the address and the operator
    can allow it, "nothing_allowed" when the login works but its own choice of
    what it may be used for is empty;
    `internal` is for classifying and logging only.
    """

    def __init__(
        self, detail: str | None, *, reason: str | None = None, internal: str = ""
    ) -> None:
        super().__init__(detail or "The check failed.")
        self.detail = detail
        self.reason = reason
        self.internal = internal or detail or ""


class UnknownOption(ValueError):
    """The value given for a select field is not one of its options. `field`
    names the field key; the value itself is never repeated."""

    def __init__(self, field: str) -> None:
        self.field = field
        super().__init__(f"not one of the field's options: {field}")


class InvalidAccessList(ValueError):
    """The value given for an `access_list` field is not a list of its entries
    with one of its levels each. `field` names the field key."""

    def __init__(self, field: str) -> None:
        self.field = field
        super().__init__(f"not a valid list of entries and levels: {field}")
