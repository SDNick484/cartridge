"""A tiny local receiver for the pre-launch hook, for ``cartridge simulate --pre-launch-hook``.

It listens on 127.0.0.1 at a random port and a random path (the way a real webhook URL carries its
secret), answers 204 and hands each event to a callback, which by default prints it as one JSON line.
"""

from __future__ import annotations

import json
import secrets
from collections.abc import Callable
from typing import Any

from aiohttp import web

HOST = "127.0.0.1"


def _print_event(event: dict[str, Any]) -> None:
    print(f"pre-launch hook: {json.dumps(event, sort_keys=True)}", flush=True)


class HookReceiver:
    def __init__(self, on_event: Callable[[dict[str, Any]], None] = _print_event) -> None:
        self.on_event = on_event
        self.events: list[dict[str, Any]] = []
        self.path = f"/hook/{secrets.token_urlsafe(12)}"
        self.port = 0
        self._runner: web.AppRunner | None = None

    @property
    def url(self) -> str:
        return f"http://{HOST}:{self.port}{self.path}"

    async def start(self) -> None:
        app = web.Application(client_max_size=64 * 1024)
        app.router.add_post(self.path, self._handle)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, HOST, 0)
        await site.start()
        server = site._server
        assert server is not None
        self.port = int(server.sockets[0].getsockname()[1])  # type: ignore[attr-defined]

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    async def _handle(self, request: web.Request) -> web.Response:
        try:
            event = await request.json()
        except ValueError:
            return web.Response(status=400)
        if not isinstance(event, dict):
            return web.Response(status=400)
        self.events.append(event)
        self.on_event(event)
        return web.Response(status=204)
