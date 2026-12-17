"""The LAN app: read routes, write routes and the guards that stand in for authentication (spec 9.1, 9.5).

The LAN side has no login, so every request must look like it came straight from a browser on this
network: no proxy headers, a Host we serve, and for writes a JSON content type, the ``X-Cartridge``
header (which forces a CORS preflight no page of ours answers) and a same-site Origin. No route or
middleware ever sets ``Access-Control-*``. The only non-JSON bodies are a cover upload (``PUT
/api/games/{id}/art``) and a system icon upload (``PUT /api/systems/{id}/icon``): an ``image/*`` type there,
which the route then narrows to PNG, JPEG or WebP for a cover and PNG or WebP for an icon.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import logging
import math
import re
import socket
import uuid
from typing import Any
from urllib.parse import urlsplit

from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import BaseRoute, Route
from starlette.types import ASGIApp, Receive, Scope, Send

from cartridge.art import EXTENSIONS, MAX_BYTES, sniff
from cartridge.catalog import RIBBON_MAX, SyncRateLimited
from cartridge.core import Core
from cartridge.errors import ApiError
from cartridge.icons import MAX_BYTES as ICON_MAX_BYTES
from cartridge.icons import is_safe_id, signature_type
from cartridge.ids import is_game_id
from cartridge.launch import LaunchRequest
from cartridge.web.common import (
    EXCEPTION_HANDLERS,
    PING_SECONDS,
    SecurityHeadersMiddleware,
    read_routes,
)
from cartridge.web.dto import game_detail_dto, system_dto

log = logging.getLogger(__name__)

FORWARDED_HEADERS = frozenset(
    {
        b"forwarded",
        b"x-forwarded-for",
        b"x-forwarded-host",
        b"x-forwarded-proto",
        b"x-real-ip",
        b"true-client-ip",
        b"cf-connecting-ip",
        b"cf-ray",
        b"via",
    }
)
SAFE_METHODS = frozenset({"GET", "HEAD"})
WILDCARD_BINDS = frozenset({"", "0.0.0.0", "::"})
MAX_BODY = 4096
RIBBON_BODY = 16384  # 200 ids at up to 64 characters would not fit MAX_BODY
UPLOAD_PATH = re.compile(r"/api/games/[^/]+/art")  # with PUT: a route whose body isn't JSON (spec 9.5)
ICON_UPLOAD_PATH = re.compile(r"/api/systems/[^/]+/icon")  # with PUT: the other one

# (path, methods, handler name): the one table write_routes() builds from and LAN_WRITE_ROUTES lists,
# so tests that iterate the latter can't miss a route.
WRITE_SPECS: list[tuple[str, tuple[str, ...], str]] = [
    ("/api/launch", ("POST",), "launch"),
    ("/api/devices/{name}/menu", ("POST",), "menu"),
    ("/api/devices/{name}/sync", ("POST",), "sync"),
    ("/api/favorites/{id}", ("POST", "DELETE"), "favorite"),
    ("/api/games/{id}/art", ("PUT", "DELETE"), "cover"),
    ("/api/ribbon", ("PUT", "DELETE"), "ribbon"),
    ("/api/systems/{id}/icon", ("PUT", "DELETE"), "system_icon"),
    ("/api/games/{id}/rating", ("PUT", "DELETE"), "rating"),
]
LAN_WRITE_ROUTES: list[tuple[str, str]] = [(m, path) for path, methods, _ in WRITE_SPECS for m in methods]


def default_lan_hosts(bind_host: str) -> frozenset[str]:
    """Names this machine answers to (spec Decisions): used when LAN_HOSTS isn't set."""
    hostname = socket.gethostname().lower()
    names = {"localhost", "127.0.0.1", "::1", hostname, f"{hostname}.local", socket.getfqdn().lower()}
    bind = bind_host.strip("[]").lower()
    if bind not in WILDCARD_BINDS:
        names.add(bind)
    with contextlib.suppress(OSError):
        names.update(str(info[4][0]).lower() for info in socket.getaddrinfo(hostname, None))
    with contextlib.suppress(OSError), socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.connect(("192.0.2.1", 9))  # picks the outbound interface; UDP connect sends nothing
        names.add(probe.getsockname()[0])
    return frozenset(n.split("%")[0] for n in names if n)  # drop IPv6 zone ids


def parse_host(value: str) -> str | None:
    """The lowercase host of a Host header value with its port removed, or None when malformed."""
    text = value.strip().lower()
    if text.startswith("["):
        end = text.find("]")
        host, rest = text[1:end], text[end + 1 :]
        if end < 0 or not (rest == "" or (rest[0] == ":" and rest[1:].isascii() and rest[1:].isdigit())):
            return None
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            return None
        return host
    host, sep, port = text.partition(":")
    if (sep and not (port.isascii() and port.isdigit())) or not host:
        return None
    return host


def parse_origin_host(origin: str) -> str | None:
    """The host of an ``http(s)://host[:port]`` Origin; anything else (including ``null``) is None."""
    try:
        parts = urlsplit(origin)
        _ = parts.port  # raises on a bad port
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or parts.path or parts.query or parts.fragment or "@" in parts.netloc:
        return None
    return parts.hostname


class LanGuard:
    def __init__(self, app: ASGIApp, hosts: frozenset[str]) -> None:
        self.app = app
        self.hosts = frozenset(h.lower() for h in hosts)

    @staticmethod
    def _refuse(message: str) -> JSONResponse:
        return JSONResponse({"code": "bad_request", "message": message}, 403)

    def _check(self, scope: Scope) -> str | None:
        headers = Headers(scope=scope)
        if any(name in FORWARDED_HEADERS for name, _ in scope["headers"]):
            return "Requests through a proxy aren't served on the LAN address."
        for name in ("host", "origin", "x-cartridge"):
            if len(headers.getlist(name)) > 1:  # which one a proxy or app would honour is ambiguous
                return f"Requests with more than one {name} header aren't accepted."
        host = parse_host(headers["host"]) if "host" in headers else None
        if host is None or host not in self.hosts:
            return "That host name isn't served here; use the address Cartridge was set up with."
        if scope["method"] in SAFE_METHODS:
            return None
        content_type = headers.get("content-type", "").split(";")[0].strip().lower()
        is_cover = UPLOAD_PATH.fullmatch(scope["path"]) is not None
        if scope["method"] == "PUT" and (is_cover or ICON_UPLOAD_PATH.fullmatch(scope["path"])):
            if not content_type.startswith("image/"):  # which image types are allowed is the route's 415
                return f"A {'cover' if is_cover else 'picture'} must be sent as the image itself."
        elif content_type != "application/json":
            return "Writes must be sent as application/json."
        if headers.get("x-cartridge") != "1":
            return "Writes must come from the Cartridge page."
        origin = headers.get("origin")
        if origin is not None and parse_origin_host(origin) not in self.hosts:
            return "Writes from another site aren't allowed."
        return None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope["type"] != "http":  # no websocket routes exist; refuse rather than skip the checks
            await send({"type": "websocket.close", "code": 1008})
            return
        problem = self._check(scope)
        if problem is not None:
            await self._refuse(problem)(scope, receive, send)
            return
        await self.app(scope, receive, send)


# -- request bodies -------------------------------------------------------------------------------


def _bad(message: str) -> ApiError:
    return ApiError(400, "bad_request", message)


async def _read_body(request: Request, limit: int = MAX_BODY) -> bytes:
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            raise _bad("That request body is too large.")
    return bytes(body)


def _parse_object(raw: bytes) -> dict[str, Any]:
    try:
        data = json.loads(raw)
    except ValueError:  # includes bad UTF-8
        raise _bad("The request body must be JSON.") from None
    if not isinstance(data, dict):
        raise _bad("The request body must be a JSON object.")
    return data


async def _json_object(request: Request) -> dict[str, Any]:
    return _parse_object(await _read_body(request))


async def _no_body(request: Request) -> None:
    """These routes take nothing; an empty body or ``{}`` is fine."""
    raw = await _read_body(request)
    if raw.strip() and _parse_object(raw):
        raise _bad("This request takes no body.")


def _launch_request(data: dict[str, Any]) -> LaunchRequest:
    if set(data) != {"device", "game", "replace", "request_id"}:
        raise _bad("A launch needs exactly device, game, replace and request_id.")
    device, game, replace, rid = data["device"], data["game"], data["replace"], data["request_id"]
    if not isinstance(device, str) or not isinstance(game, str) or not isinstance(replace, bool):
        raise _bad("device and game must be text and replace must be true or false.")
    try:
        if not isinstance(rid, str) or str(uuid.UUID(rid)) != rid.lower():
            raise ValueError
    except ValueError:
        raise _bad("request_id must be a UUID.") from None
    return LaunchRequest(device, game, replace, rid.lower())


# -- uploaded covers (spec 8.4, 9.5) ---------------------------------------------------------------


def _too_large() -> ApiError:
    return ApiError(413, "too_large", f"That image is too large; a cover can be up to {MAX_BYTES // (1024 * 1024)} MB.")


def _unsupported() -> ApiError:
    return ApiError(415, "unsupported_type", "A cover must be a PNG, JPEG or WebP image.")


async def _read_image(request: Request) -> bytes:
    """The body, read in chunks and dropped as soon as it passes the limit. Never logged."""
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BYTES:
            raise _too_large()
    return bytes(body)


# -- settings chosen in the browser (spec 9.6, 10) --------------------------------------------------


def take_settings_write(core: Core) -> None:
    """Take a token from the one bucket every settings write shares; 429 ``rate_limited`` when it is empty.

    Call it first in a route that stores a setting, before the body is read.
    """
    wait = core.settings_writes.take()
    if wait > 0:
        seconds = max(1, math.ceil(wait))
        raise ApiError(
            429,
            "rate_limited",
            f"Too many settings were saved just now; wait {seconds} s and try again.",
            retry_after=seconds,
        )


# -- icons chosen in the browser (spec 9.5, 9.6, 10) ------------------------------------------------


ICON_TYPES = frozenset({"image/png", "image/webp"})


def _icon_too_large() -> ApiError:
    return ApiError(413, "too_large", f"That image is too large; an icon can be up to {ICON_MAX_BYTES // 1024} KB.")


async def _read_icon(request: Request) -> bytes:
    """The body, read in chunks and dropped as soon as it passes the icon limit. Never logged."""
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > ICON_MAX_BYTES:
            raise _icon_too_large()
    return bytes(body)


def _ribbon_systems(known: dict[str, str], data: dict[str, Any]) -> list[str]:
    """The ids of a ``PUT /api/ribbon`` body as the catalog spells them, or the first refusal (spec 9.5)."""
    if set(data) != {"systems"}:
        raise _bad('A ribbon is sent as exactly {"systems": [...]}.')
    systems = data["systems"]
    if not isinstance(systems, list) or not all(isinstance(s, str) for s in systems):
        raise _bad("systems must be a list of system ids, each one text.")
    if len(systems) > RIBBON_MAX:
        raise ApiError(400, "too_many_systems", f"A ribbon can name at most {RIBBON_MAX} systems.")
    out: list[str] = []
    for given in systems:
        found = known.get(given.lower())
        if found is None:
            shown = given if len(given) <= 40 and given.isprintable() else "one of them"
            raise ApiError(
                400,
                "unknown_system",
                f"{shown!r} isn't a system Cartridge has games for; choose systems from the list in the editor.",
            )
        if found in out:
            raise ApiError(400, "duplicate_system", f"{found} is listed more than once; list each system once.")
        out.append(found)
    return out


# -- ratings (spec 9.5, 10) -------------------------------------------------------------------------


def _stars(data: dict[str, Any]) -> float:
    """The stars of a ``PUT /api/games/{id}/rating`` body: a JSON number from 0.5 to 5 in steps of 0.5."""
    if set(data) != {"stars"}:
        raise _bad('A rating is sent as exactly {"stars": 3.5}.')
    stars = data["stars"]
    ok = isinstance(stars, int | float) and not isinstance(stars, bool) and math.isfinite(stars)
    if not ok or not 0.5 <= stars <= 5 or not float(stars * 2).is_integer():
        raise _bad("stars must be a number from 0.5 to 5 in steps of 0.5; to remove a rating, clear it instead.")
    return float(stars)


def write_routes(core: Core) -> list[BaseRoute]:
    syncs: set[asyncio.Task[object]] = set()  # keeps fire-and-forget syncs alive until they finish

    async def launch(request: Request) -> Response:
        result = await core.launcher.launch(_launch_request(await _json_object(request)))
        return JSONResponse(result)

    async def menu(request: Request) -> Response:
        await _no_body(request)
        return JSONResponse(await core.launcher.return_to_menu(request.path_params["name"]))

    async def sync(request: Request) -> Response:
        await _no_body(request)
        device = request.path_params["name"]
        task: asyncio.Task[object] = asyncio.ensure_future(core.catalog.sync_now(device))
        syncs.add(task)
        task.add_done_callback(syncs.discard)
        await asyncio.sleep(0)  # the run's first step takes the rate-limit token or fails on an unknown device
        if task.done():
            try:
                task.result()
            except SyncRateLimited as exc:
                raise ApiError(429, "rate_limited", str(exc), retry_after=max(1, math.ceil(exc.wait))) from None
            except KeyError:  # sync_now raises it only for a device without a target
                raise ApiError(404, "unknown_device", "That device isn't configured.") from None
        else:
            task.add_done_callback(_log_failure)
        return JSONResponse({"device": device, "started": True}, 202)

    async def favorite(request: Request) -> Response:
        await _no_body(request)
        game_id = request.path_params["id"]
        on = request.method == "POST"
        if not is_game_id(game_id) or not core.catalog.set_favorite(game_id, on):
            raise ApiError(404, "unknown_game", "That game isn't in the catalog.")
        return JSONResponse({"game": game_id, "favorite": on})

    def known_game(request: Request) -> str:
        game_id = str(request.path_params["id"])
        if not is_game_id(game_id) or core.db.game(game_id) is None:
            raise ApiError(404, "unknown_game", "That game isn't in the catalog.")
        return game_id

    def updated(game_id: str) -> Response:
        item = core.catalog.game(game_id)
        play = None if item is None else core.catalog.play(item.id)
        assert item is not None and play is not None  # games are never deleted
        # What GET /api/games/{id} answers, so the sheet that sent this keeps its play history.
        return JSONResponse(game_detail_dto(item, play))

    async def cover(request: Request) -> Response:
        """PUT stores an uploaded cover for one version; DELETE goes back to the automatic one. Checks run in the
        order of spec 8.4, each with its own error; the body is the image itself, stored as received."""
        game_id = known_game(request)  # 404
        if request.method == "DELETE":
            await _no_body(request)
            if not core.art.remove_upload(game_id):
                raise ApiError(404, "no_upload", "This version has no cover of your own to remove.")
            return updated(game_id)
        content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
        if content_type not in EXTENSIONS:  # 415
            raise _unsupported()
        declared = request.headers.get("content-length")
        if declared is not None and not (declared.isascii() and declared.isdigit()):
            raise _bad("Content-Length must be a whole number.")
        if declared is not None and int(declared) > MAX_BYTES:  # 413, before a byte is read
            raise _too_large()
        wait = core.art.uploads.take()  # 429: one shared bucket, taken before the body is read
        if wait > 0:
            raise ApiError(
                429,
                "rate_limited",
                f"Too many covers were uploaded just now; wait {max(1, math.ceil(wait))} s and try again.",
                retry_after=max(1, math.ceil(wait)),
            )
        data = await _read_image(request)  # 413 as soon as the stream passes the limit
        if sniff(data) != content_type:  # 415: the first bytes must be what the type says
            raise ApiError(
                415, "unsupported_type", "That file isn't the PNG, JPEG or WebP image it says it is; choose another."
            )
        try:
            core.art.store_upload(game_id, data, content_type)
        except OSError as exc:  # the message would carry a server path: log the class only
            log.warning("Could not store an uploaded cover for %s: %s", game_id, type(exc).__name__)
            raise ApiError(
                507, "not_stored", "The cover couldn't be saved; check the server's free disk space."
            ) from None
        return updated(game_id)

    async def ribbon(request: Request) -> Response:
        """PUT stores the ribbon (the systems on it, in order; none means every system); DELETE goes back to the
        one in RIBBON_SYSTEMS. Either takes effect at once and tells every open browser to reload its ribbon."""
        take_settings_write(core)  # 429, before the body is read
        if request.method == "DELETE":
            await _no_body(request)
            if not core.catalog.reset_ribbon():
                raise ApiError(404, "no_ribbon", "No ribbon of your own is saved, so the default is already in use.")
            core.catalog.announce_ribbon()
            return JSONResponse({"stored": False})
        systems = _ribbon_systems(core.catalog.system_ids(), _parse_object(await _read_body(request, RIBBON_BODY)))
        core.catalog.set_ribbon(systems)
        core.catalog.announce_ribbon()
        return JSONResponse({"systems": systems, "stored": True})

    async def system_icon(request: Request) -> Response:
        """PUT stores an icon for one system; DELETE removes only that upload, so a dropped-in file or the bundled
        drawing shows again. Checks run in the order of spec 10, each with its own error; the answer is the system."""
        system_id = core.catalog.system_ids().get(request.path_params["id"].lower())
        if system_id is None:  # 404, spelled as the catalog spells it
            raise ApiError(404, "unknown_system", "That system isn't in the catalog.")
        if not is_safe_id(system_id):
            raise _bad("That system's id can't be used to name an icon file.")
        delete = request.method == "DELETE"
        content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
        if not delete:
            if content_type not in ICON_TYPES:  # 415
                raise ApiError(
                    415, "unsupported_type", "An icon must be a PNG or WebP image; SVG and JPEG aren't accepted."
                )
            declared = request.headers.get("content-length")
            if declared is not None and not (declared.isascii() and declared.isdigit()):
                raise _bad("Content-Length must be a whole number.")
            if declared is not None and int(declared) > ICON_MAX_BYTES:  # 413, before a byte is read
                raise _icon_too_large()
        take_settings_write(core)  # 429: the settings bucket, taken before the body is read
        if delete:
            await _no_body(request)
            if not core.icons.remove(system_id):
                raise ApiError(404, "no_upload", "This system has no icon of your own to remove.")
        else:
            data = await _read_icon(request)  # 413 as soon as the stream passes the limit
            if signature_type(data[:12]) != content_type:  # 415: the first bytes must be what the type says
                raise ApiError(
                    415, "unsupported_type", "That file isn't the PNG or WebP image it says it is; choose another."
                )
            try:
                core.icons.store(system_id, data, content_type)
            except OSError as exc:  # the message would carry a server path: log the class only
                log.warning("Could not store an uploaded icon for %s: %s", system_id, type(exc).__name__)
                raise ApiError(
                    507, "not_stored", "The icon couldn't be saved; check the server's free disk space."
                ) from None
        core.catalog.announce_ribbon()  # other open browsers read /api/systems again
        item = next((s for s in core.catalog.systems() if s.id == system_id), None)
        if item is None:  # the system lost its games meanwhile
            raise ApiError(404, "unknown_system", "That system isn't in the catalog.")
        return JSONResponse(system_dto(item, core.icons))

    async def rating(request: Request) -> Response:
        """PUT rates the tile of this version (a rating belongs to the game, not to a version); DELETE clears it.
        Both answer with the whole game, so the sheet and the tile take the new rating at once."""
        game_id = known_game(request)  # 404
        if request.method == "DELETE":
            await _no_body(request)
            if not core.catalog.clear_rating(game_id):
                raise ApiError(404, "no_rating", "This game has no rating to clear.")
            return updated(game_id)
        stars = _stars(await _json_object(request))  # 400
        core.catalog.set_rating(game_id, stars)
        return updated(game_id)

    handlers = {
        "launch": launch,
        "menu": menu,
        "sync": sync,
        "favorite": favorite,
        "cover": cover,
        "ribbon": ribbon,
        "system_icon": system_icon,
        "rating": rating,
    }
    return [Route(path, handlers[name], methods=list(methods)) for path, methods, name in WRITE_SPECS]


def _log_failure(task: asyncio.Future[object]) -> None:
    if not task.cancelled() and task.exception() is not None:
        log.error("A requested sync ended with an unexpected error.", exc_info=task.exception())


def build_lan_app(core: Core, hosts: frozenset[str], *, ping_seconds: float = PING_SECONDS) -> Starlette:
    return Starlette(
        routes=[*read_routes(core, "lan", ping_seconds=ping_seconds), *write_routes(core)],
        middleware=[Middleware(SecurityHeadersMiddleware), Middleware(LanGuard, hosts=hosts)],
        exception_handlers=EXCEPTION_HANDLERS,
    )
