"""GitHub webhook signature verification and event normalization."""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Mapping
from typing import Any

from oc8.data_rights.asker import AUTOMATIC, OUTSIDE, UNIDENTIFIED, Asker
from oc8.events.types import InboundEvent

#: Events by whether a person wrote what they report, each with every action
#: or as `event.action`. One in neither set, such as a pull request being
#: opened (its author wrote the description), leaves the cause unknown.
_WRITTEN = frozenset(
    {
        "issues.opened",
        "issue_comment",  # on a pull request, too
        "pull_request_review",
        "pull_request_review_comment",
        "discussion",
        "discussion_comment",
    }
)
_TECHNICAL = frozenset(
    {
        "push",
        "pull_request.closed",
        "pull_request.reopened",
        "pull_request.synchronize",
        "pull_request.ready_for_review",
        "pull_request.converted_to_draft",
        "release",
        "check_run",
        "check_suite",
        "status",
        "workflow_job",
        "workflow_run",
    }
)


def _cause(event: str, action: str) -> Asker:
    names = {event, f"{event}.{action}"}
    if names & _WRITTEN:
        return OUTSIDE
    return AUTOMATIC if names & _TECHNICAL else UNIDENTIFIED


def verify_github_signature(secret: str, body: bytes, signature_header: str | None) -> bool:
    if not secret or not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header)


def parse_github_event(headers: Mapping[str, str], payload: dict[str, Any]) -> InboundEvent:
    event = headers.get("X-GitHub-Event", "unknown")
    action = str(payload.get("action", ""))
    etype = f"github.{event}.{action}".rstrip(".")
    delivery_id = headers.get("X-GitHub-Delivery")
    return InboundEvent(
        source="github",
        type=etype,
        payload=payload,
        delivery_id=delivery_id,
        cause=_cause(event, action),
    )
