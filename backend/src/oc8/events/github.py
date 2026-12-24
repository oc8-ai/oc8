"""GitHub webhook signature verification and event normalization."""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Mapping
from typing import Any

from oc8.data_rights.asker import AUTOMATIC, OUTSIDE, UNIDENTIFIED, Asker
from oc8.events.types import InboundEvent

#: Actions an issue and a pull request share that change its state, not its text.
_STATE_ACTIONS = (
    "assigned",
    "closed",
    "demilestoned",
    "labeled",
    "locked",
    "milestoned",
    "reopened",
    "unassigned",
    "unlabeled",
    "unlocked",
)
#: Events by whether a person wrote what they report, each with every action
#: or as `event.action`. One in neither set leaves the cause unknown.
_WRITTEN = frozenset(
    {
        "issues.opened",
        "issues.edited",
        "issue_comment",  # on a pull request, too
        "commit_comment.created",
        "pull_request_review",
        "pull_request_review_comment",
        "discussion",
        "discussion_comment",
    }
)
#: A pull request counts as a change to the code, its description included:
#: an agent that reviews code works for nobody in particular.
_TECHNICAL = frozenset(
    {
        "push",
        "release",
        "check_run",
        "check_suite",
        "create",
        "delete",
        "deployment_status",
        "merge_group",
        "pull_request_review_thread",
        "status",
        "sub_issues",
        "workflow_job",
        "workflow_run",
        *(f"{event}.{action}" for event in ("issues", "pull_request") for action in _STATE_ACTIONS),
        "issues.deleted",
        "issues.field_added",
        "issues.field_removed",
        "issues.pinned",
        "issues.status_changed",
        "issues.transferred",
        "issues.typed",
        "issues.unpinned",
        "issues.untyped",
        "pull_request.auto_merge_disabled",
        "pull_request.auto_merge_enabled",
        "pull_request.converted_to_draft",
        "pull_request.dequeued",
        "pull_request.edited",
        "pull_request.enqueued",
        "pull_request.opened",
        "pull_request.ready_for_review",
        "pull_request.review_request_removed",
        "pull_request.review_requested",
        "pull_request.stacked",
        "pull_request.synchronize",
    }
)


def cause_of(event_type: str) -> Asker:
    """Who is behind events of the type (`InboundEvent.type`)."""
    _, _, name = event_type.partition(".")
    event, _, action = name.partition(".")
    return _cause(event, action)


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
