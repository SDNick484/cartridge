"""The optional pre-launch webhook (spec 7.3, 9.9): one POST just before a launch's first device call.

The URL is usually a credential (a home automation webhook id), so it is never logged, never put in
an error or a response: log lines carry the device name and the outcome only, and an exception is
reduced to its class name. httpx logs every request's URL at INFO, so its loggers (and httpcore's)
are muted for the duration of a hook request, in that task only. As a backstop, ``remember_secret``
registers the URL with the log redactor, so even a stray traceback can't print it.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import re
import urllib.parse
from dataclasses import dataclass

import httpx

from cartridge import __version__
from cartridge.config import PreLaunchHook
from cartridge.logsafe import register_custom_pattern

log = logging.getLogger(__name__)

HOOK_TIMEOUT = 5.0  # total, connect to status line
LIBRARY_LOGGERS = (
    "httpx",
    "httpcore.connection",
    "httpcore.http11",
    "httpcore.http2",
    "httpcore.proxy",
    "httpcore.socks",
)
_SENDING: contextvars.ContextVar[bool] = contextvars.ContextVar("cartridge_hook_sending", default=False)


class _MuteWhileSending(logging.Filter):
    """Drops library records logged by the task that is sending a hook (art fetches elsewhere still log)."""

    def filter(self, record: logging.LogRecord) -> bool:
        return not _SENDING.get()


_MUTE = _MuteWhileSending()
for _name in LIBRARY_LOGGERS:
    logging.getLogger(_name).addFilter(_MUTE)


@dataclass(frozen=True)
class HookResult:
    ok: bool
    outcome: str  # for the log: "answered 204", "timed out", "unreachable (ConnectError)", ...


def remember_secret(url: str) -> None:
    """Have the log redactor hide this URL, and its path and query on their own, wherever they appear."""
    register_custom_pattern(re.escape(url))
    parts = urllib.parse.urlsplit(url)
    tail = parts.path + (f"?{parts.query}" if parts.query else "")
    if len(tail) > 1:
        register_custom_pattern(re.escape(tail))


class HookSender:
    """Sends the pre-launch request. Each call uses its own client: no cookies or connections carry over."""

    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport

    async def send(self, device: str, hook: PreLaunchHook, payload: dict[str, object]) -> HookResult:
        result = await self._post(hook.url, payload)
        if result.ok:
            log.info("%s: pre-launch hook %s.", device, result.outcome)
        else:
            then = "launching anyway" if hook.on_failure == "continue" else "launch refused"
            log.warning("%s: pre-launch hook failed: %s; %s.", device, result.outcome, then)
        return result

    async def _post(self, url: str, payload: dict[str, object]) -> HookResult:
        timeout = HOOK_TIMEOUT
        token = _SENDING.set(True)
        try:
            async with (
                asyncio.timeout(timeout),
                httpx.AsyncClient(
                    transport=self._transport,
                    headers={"User-Agent": f"cartridge/{__version__}"},
                    follow_redirects=False,
                    trust_env=False,  # no proxy or .netrc from the environment: the URL goes only where it says
                    timeout=timeout,
                ) as client,
                client.stream("POST", url, json=payload) as response,
            ):
                status = response.status_code  # the body is never read
        except (TimeoutError, httpx.TimeoutException):
            return HookResult(False, "timed out")
        except httpx.TransportError as exc:
            return HookResult(False, f"unreachable ({type(exc).__name__})")
        except Exception as exc:  # never log the exception's text or traceback: it may quote the URL
            return HookResult(False, f"error ({type(exc).__name__})")
        finally:
            _SENDING.reset(token)
        if 200 <= status < 300:
            return HookResult(True, f"answered {status}")
        if 300 <= status < 400:
            return HookResult(False, f"answered {status} (a redirect, not followed)")
        return HookResult(False, f"answered {status}")
