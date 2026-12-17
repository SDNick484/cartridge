"""Pieces both web apps share: error shape, security headers and the read routes (spec 9)."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import AsyncIterator
from importlib import resources

from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import BaseRoute, Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, ExceptionHandler, Message, Receive, Scope, Send

from cartridge.catalog import PERIOD_DAYS, SHOT_KINDS
from cartridge.core import Core
from cartridge.db import GameFilter
from cartridge.errors import ApiError
from cartridge.events import Event, TooManyClients
from cartridge.ids import is_game_id
from cartridge.release import commit_file, read_commit
from cartridge.web.dto import (
    GamePageDTO,
    Mode,
    about_dto,
    config_dto,
    device_dto,
    devices_dto,
    facets_dto,
    game_detail_dto,
    game_dto,
    played_dto,
    recent_dto,
    stats_dto,
    sync_event_dto,
    system_dto,
)

log = logging.getLogger(__name__)

SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; connect-src 'self'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}
INTERNAL_MESSAGE = "Something went wrong; see the server log."
PING_SECONDS = 15.0
RECENT_LIMIT = 50
DEFAULT_LIMIT = 120
MAX_LIMIT = 500
ART_FOUND_CACHE = "public, max-age=604800"
ART_PLACEHOLDER_CACHE = "public, max-age=3600"  # a recorded miss expires sooner so later-found art shows up
# The sources couldn't tell, so nothing was recorded: the browser may keep the tile but asks again every time,
# and each ask retries the sources. The ETag only spares the body when they still can't tell.
ART_TRANSIENT_CACHE = "no-cache"
# An uploaded cover is cached for long only at the URL that names it (art_url's ``v``). At any other URL, the plain
# /art/<id> above all, it is revalidated every time, so removing it never leaves it stuck in a browser's cache.
ART_UPLOAD_ELSEWHERE_CACHE = "no-cache"
ICON_CACHE = "no-cache"  # the URL carries a version, and the ETag spares the body when the picture is unchanged

# -- errors and headers ---------------------------------------------------------------------------


def error_response(err: ApiError) -> JSONResponse:
    headers = {"Retry-After": str(err.retry_after)} if err.retry_after is not None else None
    return JSONResponse({**err.extra, "code": err.code, "message": err.message}, err.status, headers)


def _error(status: int, code: str, message: str, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse({"code": code, "message": message}, status, headers)


async def _api_error(request: Request, exc: Exception) -> Response:
    assert isinstance(exc, ApiError)
    return error_response(exc)


async def _http_error(request: Request, exc: Exception) -> Response:
    assert isinstance(exc, HTTPException)
    headers = dict(exc.headers) if exc.headers else None
    if exc.status_code == 404:
        return _error(404, "not_found", "There is nothing at that address.", headers)
    if exc.status_code == 405:
        return _error(405, "method_not_allowed", "That method isn't allowed here.", headers)
    return _error(exc.status_code, "bad_request", "That request couldn't be handled.", headers)


EXCEPTION_HANDLERS: dict[type[Exception], ExceptionHandler] = {
    ApiError: _api_error,
    HTTPException: _http_error,
}


class SecurityHeadersMiddleware:
    """Adds the fixed security headers to every HTTP response and turns a crash into a clean 500."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = False

        async def wrapped(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                headers = MutableHeaders(scope=message)
                for key, value in SECURITY_HEADERS.items():
                    headers[key] = value
            await send(message)

        try:
            await self.app(scope, receive, wrapped)
        except Exception:
            log.exception("Unhandled error in a web request.")  # the traceback stays in the log
            if not started:
                await _error(500, "internal", INTERNAL_MESSAGE)(scope, receive, wrapped)


# -- read routes ----------------------------------------------------------------------------------

_UINT = re.compile(r"[0-9]{1,9}")


def _bad(message: str) -> ApiError:
    return ApiError(400, "bad_request", message)


def _flag(request: Request, name: str, default: bool) -> bool:
    raw = request.query_params.get(name)
    if raw is None:
        return default
    if raw in ("1", "true"):
        return True
    if raw in ("0", "false"):
        return False
    raise _bad(f"{name} must be 1 or 0.")


def _int(request: Request, name: str, default: int, low: int, high: int | None) -> int:
    raw = request.query_params.get(name)
    if raw is None:
        return default
    value = int(raw) if _UINT.fullmatch(raw) else -1
    if value < low or (high is not None and value > high):
        bounds = f"{low} or more" if high is None else f"{low} to {high}"
        raise _bad(f"{name} must be a whole number from {bounds}.")
    return value


def _played(request: Request) -> bool | None:
    """The played filter: ``yes`` (played), ``no`` (never played), or None when it is left out."""
    raw = request.query_params.get("played")
    if raw is None:
        return None
    if raw in ("yes", "no"):
        return raw == "yes"
    raise _bad("played must be yes or no.")


MAX_TAG_PARAM = 64


def _tag_param(request: Request, name: str) -> str | None:
    """A metadata value from /api/facets (genre, board): plain text, at most 64 characters, or None when left out."""
    raw = request.query_params.get(name)
    if raw is None or raw == "":
        return None
    if len(raw) > MAX_TAG_PARAM or not raw.isprintable():
        raise _bad(f"{name} must be a value from /api/facets.")
    return raw


def _decade(request: Request) -> int | None:
    raw = request.query_params.get("decade")
    if raw is None:
        return None
    value = int(raw) if _UINT.fullmatch(raw) else -1
    if not 1900 <= value <= 2100 or value % 10:
        raise _bad("decade must be a year that ends in 0, such as 1990.")
    return value


def _game_filter(request: Request) -> tuple[GameFilter, str | None]:
    """The filter the game list and the random pick share, and the device they name (if any).

    A filter added to the list is parsed here, so the pick takes it too. The device only has to be configured
    for the list to narrow to it (``only_device``, on by default when a device is named).
    """
    params = request.query_params
    device = params.get("device") or None
    only_device = _flag(request, "only_device", device is not None)
    return GameFilter(
        system=params.get("system") or None,
        q=params.get("q") or None,
        present_on=device if only_device else None,
        favorites=_flag(request, "favorites", False),
        played=_played(request),
        include_unavailable=_flag(request, "show_unavailable", False),
        pinned=_flag(request, "pinned", False),
        genre=_tag_param(request, "genre"),
        players=_int(request, "players", 0, 1, 99) or None,
        decade=_decade(request),
        board=_tag_param(request, "board"),
    ), device


def _etag_matches(header: str | None, etag: str) -> bool:
    if header is None:
        return False
    tags = [t.strip().removeprefix("W/") for t in header.split(",")]
    return "*" in tags or etag in tags


def read_routes(core: Core, mode: Mode, *, ping_seconds: float = PING_SECONDS) -> list[BaseRoute]:
    async def index(request: Request) -> Response:
        page = resources.files("cartridge").joinpath("static", "index.html")
        return HTMLResponse(page.read_bytes())

    commit_path = commit_file()  # fixed per process; the file itself is read on every request

    async def healthz(request: Request) -> Response:
        # LAN only (spec 9.5): the commit is what ha-deploy checks after a deploy, over loopback.
        ready = core.db.ping()
        body = {"status": "ok" if ready else "not_ready"}
        if (commit := read_commit(commit_path)) is not None:
            body["commit"] = commit
        return JSONResponse(body, 200 if ready else 503)

    async def config(request: Request) -> Response:
        return JSONResponse(config_dto(core, mode))

    async def devices(request: Request) -> Response:
        return JSONResponse(devices_dto(core))

    async def systems(request: Request) -> Response:
        return JSONResponse([system_dto(s, core.icons) for s in core.catalog.systems()])

    async def games(request: Request) -> Response:
        offset = _int(request, "offset", 0, 0, None)
        f, device = _game_filter(request)
        try:
            page = core.catalog.games(
                f, device=device, offset=offset, limit=_int(request, "limit", DEFAULT_LIMIT, 1, MAX_LIMIT)
            )
        except KeyError:  # catalog raises it only for an unconfigured device
            raise ApiError(404, "unknown_device", "That device isn't configured.") from None
        return JSONResponse(GamePageDTO(games=[game_dto(i) for i in page.items], total=page.total, offset=offset))

    async def random_game(request: Request) -> Response:
        f, device = _game_filter(request)
        try:
            item = core.catalog.pick(f, device=device)
        except KeyError:
            raise ApiError(404, "unknown_device", "That device isn't configured.") from None
        if item is None:
            raise ApiError(404, "no_match", "Nothing matches to pick from. Try another search or filter.")
        return JSONResponse(game_dto(item))

    async def facets(request: Request) -> Response:
        f, device = _game_filter(request)
        try:
            found = core.catalog.facets(f, device=device)
        except KeyError:
            raise ApiError(404, "unknown_device", "That device isn't configured.") from None
        return JSONResponse(facets_dto(found))

    async def about(request: Request) -> Response:
        game_id = request.path_params["id"]
        found = await core.catalog.about(game_id) if is_game_id(game_id) else None
        if found is None:
            raise ApiError(404, "unknown_game", "That game isn't in the catalog.")
        return JSONResponse(about_dto(found))

    async def shot(request: Request) -> Response:
        game_id, kind = request.path_params["id"], request.path_params["kind"]
        if kind not in SHOT_KINDS:
            raise ApiError(404, "not_found", "There is nothing at that address.")
        if not is_game_id(game_id) or core.db.game(game_id) is None:
            raise ApiError(404, "unknown_game", "That game isn't in the catalog.")
        result = await core.art.shot(game_id, kind)
        if result is None:
            raise ApiError(404, "no_image", "No device that is on right now has that picture of this game.")
        headers = {"ETag": result.etag, "Cache-Control": ART_FOUND_CACHE}
        if _etag_matches(request.headers.get("if-none-match"), result.etag):
            return Response(status_code=304, headers=headers)
        return Response(result.body, media_type=result.content_type, headers=headers)

    async def game(request: Request) -> Response:
        game_id = request.path_params["id"]
        item = core.catalog.game(game_id) if is_game_id(game_id) else None
        play = None if item is None else core.catalog.play(item.id)
        if item is None or play is None:
            raise ApiError(404, "unknown_game", "That game isn't in the catalog.")
        return JSONResponse(game_detail_dto(item, play))

    async def recent(request: Request) -> Response:
        return JSONResponse([recent_dto(r) for r in core.catalog.recent(RECENT_LIMIT)])

    async def stats(request: Request) -> Response:
        period = request.query_params.get("period", "30d")
        if period not in PERIOD_DAYS:
            raise _bad(f"period must be one of {', '.join(PERIOD_DAYS)}.")
        return JSONResponse(
            stats_dto(core.catalog.stats(period), core.catalog.library(), core.catalog.ratings(), core.icons)
        )

    async def continue_playing(request: Request) -> Response:
        return JSONResponse([played_dto(p) for p in core.catalog.continue_playing()])

    async def art(request: Request) -> Response:
        game_id = request.path_params["id"]
        result = await core.art.get(game_id) if is_game_id(game_id) else None
        if result is None:
            raise ApiError(404, "unknown_game", "That game isn't in the catalog.")
        cache = ART_FOUND_CACHE if result.found else ART_TRANSIENT_CACHE if result.transient else ART_PLACEHOLDER_CACHE
        if result.upload is not None and request.query_params.get("v") != result.upload:
            cache = ART_UPLOAD_ELSEWHERE_CACHE
        headers = {"ETag": result.etag, "Cache-Control": cache}
        if _etag_matches(request.headers.get("if-none-match"), result.etag):
            return Response(status_code=304, headers=headers)
        return Response(result.body, media_type=result.content_type, headers=headers)

    async def icon(request: Request) -> Response:
        # Keyed by system id, never by file name; only a picture the user dropped in is served here (spec 10).
        found = core.icons.read(request.path_params["id"])
        if found is None:
            raise ApiError(404, "unknown_icon", "That system has no custom icon.")
        body, info = found
        headers = {"ETag": f'"{info.version}"', "Cache-Control": ICON_CACHE}
        if _etag_matches(request.headers.get("if-none-match"), headers["ETag"]):
            return Response(status_code=304, headers=headers)
        return Response(body, media_type=info.content_type, headers=headers)

    def sse_frame(event: str, data: object) -> bytes:
        return f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n".encode()

    def frame_for(event: Event) -> bytes | None:
        kind = str(event.get("type", "message"))
        if kind == "device":
            try:  # the whole card, so the UI needn't refetch
                return sse_frame(kind, device_dto(core, str(event.get("device"))))
            except KeyError:
                return None
        if kind in ("sync.started", "sync.finished"):
            return sse_frame(kind, sync_event_dto(event))
        if kind == "ribbon":  # the ribbon changed: nothing to carry, the browser reads it again
            return sse_frame(kind, {})
        log.debug("Dropped an unknown hub event type: %r", kind)
        return None

    async def stream() -> AsyncIterator[bytes]:
        try:
            async with core.hub.subscribe(mode) as events:
                yield sse_frame("hello", devices_dto(core))
                pending = asyncio.ensure_future(anext(events))
                try:
                    while True:
                        # wait() leaves the read running on timeout; wait_for would cancel it and end the stream
                        await asyncio.wait({pending}, timeout=ping_seconds)
                        if not pending.done():
                            yield b": ping\n\n"
                            continue
                        try:
                            event = pending.result()
                        except StopAsyncIteration:  # the hub closed
                            return
                        pending = asyncio.ensure_future(anext(events))
                        if (frame := frame_for(event)) is not None:
                            yield frame
                finally:
                    pending.cancel()
        except TooManyClients:  # lost a race for the last slot after the pre-check passed
            return

    async def events(request: Request) -> Response:
        if core.hub.client_count(mode) >= core.hub.max_clients:
            raise ApiError(503, "too_many_clients", f"Too many {mode} clients are connected; close another tab.")
        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    routes: list[BaseRoute] = [
        Route("/", index),
        Mount("/static", StaticFiles(packages=[("cartridge", "static")])),
        Route("/api/config", config),
        Route("/api/devices", devices),
        Route("/api/systems", systems),
        Route("/api/games", games),
        Route("/api/games/random", random_game),
        Route("/api/games/{id}", game),
        Route("/api/games/{id}/about", about),
        Route("/api/facets", facets),
        Route("/api/recent", recent),
        Route("/api/stats", stats),
        Route("/api/continue", continue_playing),
        Route("/api/events", events),
        Route("/art/{id}", art),
        Route("/art/{id}/{kind}", shot),
        Route("/icons/{id}", icon),
    ]
    if mode == "lan":
        routes.append(Route("/healthz", healthz))
    return routes
