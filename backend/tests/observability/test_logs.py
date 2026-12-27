"""The backend configured no logging handler at all.

Not a cosmetic gap: a live approval-path failure had to be diagnosed from
`docker events`, `docker inspect` and the audit table, because every WARNING the
code emitted -- including the ones written specifically to explain that failure --
propagated to a root logger with no handler and was dropped on the floor.

These tests configure a THROWAWAY logger rather than the real root: pytest's own
logging plugin owns root's handlers during a test, so asserting on them there
would measure pytest, not this module.
"""

from __future__ import annotations

import io
import logging
import threading
import time
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, WebSocket

from oc8.config import Settings
from oc8.observability.logs import setup_logging


def _target() -> logging.Logger:
    """A private stand-in for the root logger, with a name no one else uses."""
    logger = logging.getLogger(f"logs-test-{uuid.uuid4().hex}")
    logger.propagate = False
    return logger


def _captured(logger: logging.Logger) -> io.StringIO:
    stream = io.StringIO()
    logger.handlers[0].stream = stream  # type: ignore[attr-defined]
    return stream


def test_a_module_logger_actually_reaches_a_handler() -> None:
    """The symptom, stated as a test: something logs, and it comes out."""
    root = _target()
    setup_logging(Settings(log_level="INFO"), root=root)
    stream = _captured(root)

    logging.getLogger(f"{root.name}.somewhere").warning("the container never came up")

    assert "the container never came up" in stream.getvalue()


def test_the_level_comes_from_configuration() -> None:
    root = _target()
    setup_logging(Settings(log_level="WARNING"), root=root)
    stream = _captured(root)

    logging.getLogger(f"{root.name}.somewhere").info("chatter")
    logging.getLogger(f"{root.name}.somewhere").warning("trouble")

    assert "chatter" not in stream.getvalue()
    assert "trouble" in stream.getvalue()


def test_setting_up_twice_does_not_double_every_line() -> None:
    """Both the API's lifespan and a CLI entrypoint may call it in the same
    process; two handlers would print everything twice."""
    root = _target()

    setup_logging(Settings(), root=root)
    setup_logging(Settings(), root=root)

    assert len(root.handlers) == 1


def test_an_existing_handler_is_left_alone() -> None:
    """Under a host that already configured logging -- uvicorn's own config, a
    test runner's capture, an operator's dictConfig -- adding ours on top would
    duplicate every line."""
    root = _target()
    theirs = logging.StreamHandler()
    root.addHandler(theirs)

    setup_logging(Settings(), root=root)

    assert root.handlers == [theirs]


def test_the_line_says_which_logger_spoke() -> None:
    """A message without its logger name is nearly useless in a system where a
    gateway, a runtime and a worker all warn about the same run."""
    root = _target()
    setup_logging(Settings(log_level="INFO"), root=root)
    stream = _captured(root)

    logging.getLogger(f"{root.name}.runtime.nanoclaw").warning("parked")

    assert f"{root.name}.runtime.nanoclaw" in stream.getvalue()


def test_an_unknown_level_name_does_not_silence_the_process() -> None:
    """A typo in OC8_LOG_LEVEL must not be the reason nobody hears about the
    next production failure."""
    root = _target()

    setup_logging(Settings(log_level="LOUD"), root=root)
    stream = _captured(root)
    logging.getLogger(f"{root.name}.somewhere").info("still audible")

    assert "still audible" in stream.getvalue()


# ----------------------------------------------------- secrets in log lines
#
# httpx logs every request at INFO with its full URL, and Telegram's Bot API
# puts the bot token in the path (`/bot<TOKEN>/getFile`). With the worker's
# root at INFO that wrote the token into `docker compose logs` on every voice
# message. The fix is central: httpx/httpcore are quieted, and every line is
# redacted on its way out as defence in depth for anything else that logs URLs.


def test_httpx_and_httpcore_are_quieted_to_warning() -> None:
    root = _target()
    setup_logging(Settings(log_level="DEBUG"), root=root)

    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpcore").level == logging.WARNING


def test_a_bot_token_in_a_url_is_masked() -> None:
    root = _target()
    setup_logging(Settings(log_level="INFO"), root=root)
    stream = _captured(root)

    logging.getLogger(f"{root.name}.x").info(
        "HTTP Request: GET %s", "https://api.telegram.org/file/bot123:SECRET-tok/voice/a.oga"
    )

    assert "SECRET-tok" not in stream.getvalue()
    assert "https://api.telegram.org/file/bot***/voice/a.oga" in stream.getvalue()


def test_a_bearer_token_is_masked() -> None:
    root = _target()
    setup_logging(Settings(log_level="INFO"), root=root)
    stream = _captured(root)

    logging.getLogger(f"{root.name}.x").warning("sent Authorization: Bearer sk-live-abc123 there")

    assert "sk-live-abc123" not in stream.getvalue()
    assert "Bearer ***" in stream.getvalue()


def test_a_traceback_is_masked_too() -> None:
    root = _target()
    setup_logging(Settings(log_level="INFO"), root=root)
    stream = _captured(root)

    try:
        raise RuntimeError("GET https://api.telegram.org/bot123:SECRET-tok/getFile failed")
    except RuntimeError:
        logging.getLogger(f"{root.name}.x").exception("boom")

    assert "SECRET-tok" not in stream.getvalue()
    assert "/bot***/getFile" in stream.getvalue()


def test_an_existing_handler_gets_the_redaction_once() -> None:
    """A host's own handler is kept (no second handler), but it still must not
    print a token; calling twice adds the filter once."""
    root = _target()
    stream = io.StringIO()
    theirs = logging.StreamHandler(stream)
    root.addHandler(theirs)

    setup_logging(Settings(), root=root)
    setup_logging(Settings(), root=root)
    logging.getLogger(f"{root.name}.x").warning("https://api.telegram.org/botSECRET/x")

    assert root.handlers == [theirs]
    assert len(theirs.filters) == 1
    assert "SECRET" not in stream.getvalue()


class _Keeping(logging.Handler):
    """Keeps every record it is asked to emit."""

    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def test_a_log_call_with_mismatched_args_still_does_not_raise() -> None:
    """A filter runs outside `Handler.handleError`: if redaction raised on a
    record whose message cannot be formatted, the CALLER's `logger.warning`
    would raise -- a logging slip must never break the code that logs."""
    root = _target()
    keeping = _Keeping()
    root.addHandler(keeping)
    setup_logging(Settings(), root=root)

    logging.getLogger(f"{root.name}.x").warning("%d items", "x")

    [record] = keeping.records
    assert (record.msg, record.args) == ("%d items", ("x",))


@pytest.fixture
def _uvicorn_logs() -> Iterator[None]:
    """At uvicorn's own level, whatever root's is, and as they were afterwards."""
    loggers = [logging.getLogger(n) for n in ("uvicorn", "uvicorn.access", "uvicorn.error")]
    before = [(one, one.level, one.propagate, [*one.handlers], [*one.filters]) for one in loggers]
    for one in loggers:
        one.setLevel(logging.INFO)
    yield
    for one, level, propagate, handlers, filters in before:
        one.setLevel(level)
        one.propagate, one.handlers, one.filters = propagate, handlers, filters


@pytest.mark.usefixtures("_uvicorn_logs")
def test_uvicorns_own_handlers_are_redacted_too() -> None:
    """uvicorn's access and error loggers do not propagate to root: their own
    handlers get the filter as well."""
    access = logging.getLogger("uvicorn.access")
    theirs = logging.StreamHandler(io.StringIO())
    access.addHandler(theirs)
    try:
        setup_logging(Settings(), root=_target())
        access.info("GET /bot123:SECRET/x")
        assert "GET /bot***/x" in theirs.stream.getvalue()
    finally:
        access.removeHandler(theirs)


@pytest.mark.usefixtures("_uvicorn_logs")
def test_uvicorns_access_format_still_works_after_redaction() -> None:
    """uvicorn's access formatter unpacks `record.args`: redaction masks the
    path inside the args instead of collapsing them, so the line still prints."""
    from uvicorn.logging import AccessFormatter

    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(AccessFormatter('%(client_addr)s - "%(request_line)s" %(status_code)s'))
    access = logging.getLogger("uvicorn.access")
    access.addHandler(handler)
    try:
        setup_logging(Settings(), root=_target())
        access.info(
            '%s - "%s %s HTTP/%s" %d',
            "127.0.0.1:1",
            "GET",
            "/bot123:SECRET/getFile",
            "1.1",
            200,
        )
        line = stream.getvalue()
        assert "SECRET" not in line
        assert "GET /bot***/getFile HTTP/1.1" in line
        assert "200" in line
    finally:
        access.removeHandler(handler)


def test_a_secret_in_a_non_string_argument_is_masked() -> None:
    """httpx logs its request URL as an `httpx.URL`, not a str: the masked
    record must not print the token whatever the argument's type."""
    root = _target()
    keeping = _Keeping()
    root.addHandler(keeping)
    setup_logging(Settings(), root=root)

    url = httpx.URL("https://api.telegram.org/file/bot123:SECRET/voice.ogg")
    logging.getLogger(f"{root.name}.x").warning("HTTP Request: %s %s", "GET", url)
    logging.getLogger(f"{root.name}.x").warning("parts %r", ["/bot123:SECRET/x"])

    assert all("SECRET" not in r.getMessage() for r in keeping.records)
    assert len(keeping.records) == 2


# ------------------------------------------------------- what somebody asks for
#
# A search is in the query string (`/world/search?q=`), and the container log is
# read by others than the one who searched.


@pytest.mark.usefixtures("_uvicorn_logs")
@pytest.mark.parametrize("http", ["httptools", "h11"])
def test_a_running_server_logs_no_query_string(http: str, capsys: Any) -> None:
    """uvicorn as it is started for real: its own handlers and formatters."""
    import uvicorn
    from websockets.sync.client import connect

    app = FastAPI()

    @app.get("/things/{name}")
    async def things(name: str) -> str:
        if name == "broken":
            raise RuntimeError("it broke at /bot123:SECRET/x")
        return name

    @app.websocket("/live")
    async def live(socket: WebSocket) -> None:
        await socket.accept()
        await socket.close()

    # It sets its loggers up here, and oc8 later, when the app starts.
    server = uvicorn.Server(uvicorn.Config(app, port=0, http=http))  # type: ignore[arg-type]
    setup_logging(Settings(), root=_target())
    thread = threading.Thread(target=server.run)
    thread.start()
    try:
        until = time.monotonic() + 10
        while not server.started and time.monotonic() < until:
            time.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        for path in ("things/a", "things/broken", "nowhere", "things/b%3Fc", "webhooks/divorce"):
            httpx.get(f"http://127.0.0.1:{port}/{path}?q=divorce&ref=1?2")
        with connect(f"ws://127.0.0.1:{port}/live?token=divorce"):
            pass
    finally:
        server.should_exit = True
        thread.join(10)
    said = capsys.readouterr()
    assert "divorce" not in said.out + said.err and "ref=" not in said.out + said.err
    for line in (
        '"GET /things/a HTTP/1.1" 200 OK',
        '"GET /things/broken HTTP/1.1" 500 Internal Server Error',
        '"GET /nowhere HTTP/1.1" 404 Not Found',
        '"GET /things/b%3Fc HTTP/1.1" 200 OK',
        # Whoever has the token can start the agent.
        '"GET /webhooks/*** HTTP/1.1" 404 Not Found',
    ):
        assert line in said.out
    assert '"WebSocket /live" [accepted]' in said.err and "it broke at /bot***/x" in said.err


@pytest.mark.usefixtures("_uvicorn_logs")
def test_the_query_string_goes_whoever_owns_the_handler() -> None:
    """Also with a log config of the operator's, set up twice."""
    root = _target()
    setup_logging(Settings(), root=root)
    setup_logging(Settings(), root=root)
    access, keeping = logging.getLogger("uvicorn.access"), _Keeping()
    access.addHandler(keeping)

    line = '%s - "%s %s HTTP/%s" %d'
    access.info(line, "127.0.0.1:1", "GET", "/search?q=divorce", "1.1", 200)
    access.info("no args, is that right?")

    assert [r.getMessage() for r in keeping.records] == [
        '127.0.0.1:1 - "GET /search HTTP/1.1" 200',
        "no args, is that right?",
    ]
    assert len(access.filters) == 1
