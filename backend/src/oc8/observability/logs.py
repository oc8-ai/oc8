# backend/src/oc8/observability/logs.py
"""Stdlib logging setup for every oc8 process.

Until this existed, nothing in the backend ever attached a handler: no
`basicConfig`, no `dictConfig`. Uvicorn configures its OWN loggers, so requests
were visible, but every `logging.getLogger(__name__)` in `oc8.*` propagated to a
root logger with no handler and was discarded. The cost showed up the first time
something failed in a way tests could not reach: a live approval-path defect had
to be reconstructed from `docker events`, `docker inspect` and the audit table,
while the warnings written specifically to explain it went nowhere.

Deliberately small. Structured/JSON logging and log shipping belong with the OTel
work in this package; this is the part whose absence makes a production failure
undiagnosable.
"""

from __future__ import annotations

import logging
import re
import sys
from typing import Final

from oc8.config import Settings

_FORMAT = "%(asctime)s %(levelname)-8s %(name)s: %(message)s"

#: Libraries that log every request with its full URL at INFO. Telegram's Bot
#: API puts the bot token in the path (`/bot<TOKEN>/getFile`), so at the
#: worker's INFO they wrote a credential into the process log on every call.
_CHATTY: Final = ("httpx", "httpcore")

#: What a log line must never carry: a Telegram bot token in a URL path, the
#: token of a webhook (whoever has it can start the agent; Discord has its own
#: in the same place, after an id), and a bearer token. Defence in depth behind
#: quieting `_CHATTY` -- anything else that logs a URL or a header is masked the
#: same way.
_SECRETS: Final = (
    (re.compile(r"/bot[^/\s]+/"), "/bot***/"),
    (re.compile(r"/webhooks/[^?\s\"'<>)]+"), "/webhooks/***"),
    (re.compile(r"Bearer\s+\S+"), "Bearer ***"),
)

#: uvicorn's loggers keep their own handlers and do not propagate to root.
#: "uvicorn.error" has none itself and hands its records to "uvicorn".
_UVICORN = ("uvicorn", "uvicorn.access", "uvicorn.error")

#: The loggers that write a line for each request or WebSocket.
_REQUESTS = ("uvicorn.access", "uvicorn.error")


def redact(text: str) -> str:
    for pattern, mask in _SECRETS:
        text = pattern.sub(mask, text)
    return text


def _masked(value: object) -> object:
    """A string is masked as it is; any other value that would print a secret
    (an `httpx.URL`, an exception) is replaced by its masked text."""
    if isinstance(value, str):
        return redact(value)
    text = str(value)
    masked = redact(text)
    return masked if masked != text else value


def _leaks(record: logging.LogRecord) -> bool:
    message = record.getMessage()
    return redact(message) != message


class RedactingFilter(logging.Filter):
    """Masks `_SECRETS` in a record's message and traceback before any
    handler formats it. Attached to root's handlers (a logger's own filter
    would not see records that propagate up from other loggers)."""

    def filter(self, record: logging.LogRecord) -> bool:
        # A filter runs outside `Handler.handleError`: anything raised here
        # would raise in the code that logged. A record that cannot be
        # formatted (mismatched args) passes untouched, for the handler to
        # report as it always has.
        try:
            message = record.getMessage()
            if redact(message) != message:
                # Mask the parts first: a formatter may read `args`
                # structurally (uvicorn's access formatter unpacks it).
                if isinstance(record.msg, str):
                    record.msg = redact(record.msg)
                if isinstance(record.args, tuple):
                    record.args = tuple(_masked(a) for a in record.args)
                elif isinstance(record.args, dict):
                    record.args = {k: _masked(v) for k, v in record.args.items()}
                # Whatever still prints a secret once formatted (a secret split
                # across parts, a %r of a container) is collapsed to the
                # masked text: a lost structure beats a leaked token.
                if _leaks(record):
                    record.msg, record.args = redact(record.getMessage()), None
            if record.exc_info and not record.exc_text:
                record.exc_text = logging.Formatter().formatException(record.exc_info)
            if record.exc_text:
                record.exc_text = redact(record.exc_text)
            if record.stack_info:
                record.stack_info = redact(record.stack_info)
        except Exception:
            pass
        return True


class QueryFilter(logging.Filter):
    """Cuts the query string off a request's line. It holds what somebody searches
    for, and the token of a WebSocket, as a browser can send that nowhere else.
    Attached to the loggers themselves, so it holds whatever handler prints the line."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(
                arg.partition("?")[0] if isinstance(arg, str) else arg for arg in record.args
            )
        return True


def setup_logging(settings: Settings, *, root: logging.Logger | None = None) -> None:
    """Give the root logger a handler, once, and keep secrets out of it.

    Idempotent and deferential: if anything has already configured root -- the
    host's uvicorn config, a test runner's capture, an operator's own dictConfig --
    it is left alone, because a second handler prints every line twice and that is
    worse than the format not being ours.

    `root` exists so the tests can watch this happen to a logger of their own:
    pytest's logging plugin owns the real root's handlers during a test, so
    asserting on them there would measure pytest instead of this function.

    Whoever owns the handlers, every one of root's gets a `RedactingFilter`
    (once), uvicorn's lines about requests lose their query string, and
    httpx/httpcore are held at WARNING: their INFO request lines
    quote URLs that hold credentials.
    """
    root = root if root is not None else logging.getLogger()
    # An unknown level name falls back to INFO rather than raising or silencing:
    # a typo in the environment must not be the reason nobody hears about the
    # next production failure.
    level = logging.getLevelNamesMapping().get(settings.log_level.upper(), logging.INFO)
    root.setLevel(level)
    for name in _CHATTY:
        logging.getLogger(name).setLevel(logging.WARNING)
    if not root.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter(_FORMAT))
        root.addHandler(handler)
    # A host's own handler is kept, but it must not print a token either --
    # nor may uvicorn's, whose loggers do not propagate to root.
    handlers = [
        *root.handlers,
        *(h for name in _UVICORN for h in logging.getLogger(name).handlers),
    ]
    for handler in handlers:
        if not any(isinstance(f, RedactingFilter) for f in handler.filters):
            handler.addFilter(RedactingFilter())
    for name in _REQUESTS:
        logger = logging.getLogger(name)
        if not any(isinstance(f, QueryFilter) for f in logger.filters):
            logger.addFilter(QueryFilter())
