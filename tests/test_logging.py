"""The service log: UTC timestamps, client loggers quieted above DEBUG, and each uvicorn line written once."""

import logging
import re
from collections.abc import Iterator
from datetime import UTC, datetime

import pytest

from cartridge.cli import _setup_logging

LINE = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z) (\w+) ([\w.]+): (.*)$")
MANAGED = ("", "httpx", "httpcore", "uvicorn", "uvicorn.error", "uvicorn.access", "uvicorn.asgi")


@pytest.fixture(autouse=True)
def restore_logging() -> Iterator[None]:
    """_setup_logging changes the root handler and several logger levels: put them back after each test."""
    root = logging.getLogger()
    saved_handlers, saved_level = root.handlers[:], root.level
    saved = {name: (logging.getLogger(name).level, logging.getLogger(name).propagate) for name in MANAGED}
    saved_handler_lists = {name: logging.getLogger(name).handlers[:] for name in MANAGED}
    yield
    root.handlers[:] = saved_handlers
    root.setLevel(saved_level)
    for name in MANAGED:
        logger = logging.getLogger(name)
        logger.setLevel(saved[name][0])
        logger.propagate = saved[name][1]
        logger.handlers[:] = saved_handler_lists[name]


def test_a_formatted_line_starts_with_a_utc_timestamp(capsys: pytest.CaptureFixture[str]) -> None:
    _setup_logging({"LOG_LEVEL": "INFO"})
    before = datetime.now(UTC).replace(microsecond=0)
    logging.getLogger("cartridge.example").info("Office: No answer")
    after = datetime.now(UTC)

    (line,) = capsys.readouterr().err.splitlines()
    match = LINE.match(line)
    assert match, line
    stamp, level, name, message = match.groups()
    assert (level, name, message) == ("INFO", "cartridge.example", "Office: No answer")
    # Seconds, UTC ("Z"): the stamp falls between the moments either side of the call.
    parsed = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    assert before <= parsed <= after


def test_httpx_info_is_dropped_at_info_and_kept_at_debug(capsys: pytest.CaptureFixture[str]) -> None:
    _setup_logging({"LOG_LEVEL": "INFO"})
    logging.getLogger("httpx").info('HTTP Request: GET https://example.com/a "HTTP/1.1 404 Not Found"')
    logging.getLogger("httpcore").info("connection closed")
    assert capsys.readouterr().err == ""

    _setup_logging({"LOG_LEVEL": "DEBUG"})
    logging.getLogger("httpx").info('HTTP Request: GET https://example.com/a "HTTP/1.1 404 Not Found"')
    assert "HTTP Request: GET https://example.com/a" in capsys.readouterr().err


def test_httpx_warnings_still_show_at_info(capsys: pytest.CaptureFixture[str]) -> None:
    _setup_logging({"LOG_LEVEL": "INFO"})
    logging.getLogger("httpx").warning("request failed")
    assert "WARNING httpx: request failed" in capsys.readouterr().err


def test_each_uvicorn_line_is_written_once(capsys: pytest.CaptureFixture[str]) -> None:
    _setup_logging({"LOG_LEVEL": "INFO"})
    logging.getLogger("uvicorn.error").info("Started server process")
    logging.getLogger("uvicorn.error").error("Could not listen")
    err = capsys.readouterr().err
    assert err.count("Started server process") == 1
    assert err.count("Could not listen") == 1
    assert "uvicorn.error: Started server process" in err
