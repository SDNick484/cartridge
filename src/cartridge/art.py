"""Artwork chain, cache and placeholder (spec 8): Zaparoo ``media.image``, then libretro-thumbnails, then a tile.

A tile is never stored as "found". A miss (``status none``) is recorded only when at least one source
answered "no art" and none was unable to tell (rate limited, network error), so a transient failure is
retried on the next request. While a miss is valid (7 days) the placeholder is served without any fetch.
The cache file's path is stored relative to ``art_dir`` and never leaves this module. One resolution per
game id runs at a time; libretro gets one request per second and is paused after a 429.

A device's catalog row says whether it holds a cover (``has_cover``, stored per device and game by a sync).
It changes three things: a device that says false isn't asked for ``media.image`` (unknown still means ask);
a remembered miss is retried at once, from the devices only, after a sync in which an online device reports
a cover; and libretro art is replaced by the device's once a device reports one. Each retry or replacement
happens at most once per sync, so a device that reports a cover it can't serve isn't asked on every request.

A cover someone uploaded (spec 8.4) is user data, not cache: it lives in ``uploads_dir`` beside ``art_dir``, its row
has ``source = upload``, and it wins over every source. A game with none of its own shows another member's of its
group (the primary's first). Nothing automatic replaces it: ``Database.set_art`` won't overwrite an upload row, the
libretro upgrade and the miss retry never match one, and ``_store`` never touches a file an upload row names.

Screenshots and title shots (spec 10) are a kind of their own: ``shot`` asks an online device that has the game for
exactly that kind and keeps the bytes under ``art_dir/shots/<kind>/``, a refetchable cache with no database row. So no
cover rule (``has_cover``, the libretro upgrade, misses, uploads) applies to them, and neither kind can ever replace or
be replaced by a cover.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import os
import re
import time
import urllib.parse
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal
from xml.sax.saxutils import escape

import anyio
import httpx

from cartridge.catalog import SHOT_KINDS, Catalog, utcnow
from cartridge.db import ArtRow, Database
from cartridge.ratelimit import TokenBucket
from cartridge.registry import DeviceRegistry
from cartridge.targets.base import TargetError, TargetRef

log = logging.getLogger(__name__)

LIBRETRO_BASE = "https://thumbnails.libretro.com"
MAX_SIZE = 512
MAX_BYTES = 5 * 1024 * 1024
MISS_DAYS = 7
DEVICE_COOL_OFF = 60.0  # seconds a device that couldn't answer media.image is left alone
DEFAULT_PAUSE = 60.0
PREFETCH_CONCURRENCY = 2
REQUEST_TIMEOUT = 10.0
TOTAL_TIMEOUT = 15.0
ACQUIRE_TIMEOUT = 5.0

EXTENSIONS = {"image/webp": "webp", "image/png": "png", "image/jpeg": "jpg"}
SHOT_MAX_SIZE = 640
SHOT_MISS_SECONDS = 600.0  # a kind no online device could give isn't asked for again for this long
UPLOAD_BURST = 10  # uploaded covers: one shared bucket (spec 9.6)
UPLOAD_PER_SECOND = 1 / 5

PLAYLISTS: dict[str, str] = {
    "SNES": "Nintendo - Super Nintendo Entertainment System",
    "Genesis": "Sega - Mega Drive - Genesis",
    "NES": "Nintendo - Nintendo Entertainment System",
    "GBA": "Nintendo - Game Boy Advance",
    "Gameboy": "Nintendo - Game Boy",
    "GameboyColor": "Nintendo - Game Boy Color",
    "MasterSystem": "Sega - Master System - Mark III",
    "GameGear": "Sega - Game Gear",
    "TurboGrafx16": "NEC - PC Engine - TurboGrafx 16",
    "PSX": "Sony - PlayStation",
    "Nintendo64": "Nintendo - Nintendo 64",
    "Atari2600": "Atari - 2600",
    "NeoGeo": "SNK - Neo Geo",
}

# Dark enough that white text clears 4.5:1 (a test computes it for every entry).
DEFAULT_COLOR = "#374151"
SYSTEM_COLORS: dict[str, str] = {
    "SNES": "#4b3f8f",
    "Genesis": "#1f4e79",
    "NES": "#8a2b2b",
    "GBA": "#4a3a8a",
    "Gameboy": "#3f5a2a",
    "GameboyColor": "#6b2f7a",
    "MasterSystem": "#8a2f2f",
    "GameGear": "#1c4a5a",
    "TurboGrafx16": "#7a3b12",
    "PSX": "#3d4451",
    "Nintendo64": "#2a6b3a",
    "Atari2600": "#6b4a1c",
    "NeoGeo": "#7a1f3d",
}

_RESERVED = re.compile(r'[&*/:`<>?\\|"]')


def libretro_url(system_id: str, rel_path: str) -> str | None:
    playlist = PLAYLISTS.get(system_id)
    base = rel_path.replace("\\", "/").rsplit("/", 1)[-1]
    # ASSUMPTION L-THUMB-URL: Named_Boxarts/<file name without extension, reserved characters as _>.png
    name = _RESERVED.sub("_", os.path.splitext(base)[0])
    if playlist is None or not name:
        return None
    return f"{LIBRETRO_BASE}/{urllib.parse.quote(playlist)}/Named_Boxarts/{urllib.parse.quote(name)}.png"


def sniff(data: bytes) -> str | None:
    """The image type the first bytes say (PNG, JPEG or WebP signature), or None. Never the name or the header."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _wrap(title: str, width: int = 14, max_lines: int = 5) -> list[str]:
    lines: list[str] = []
    current = ""
    for word in (w[:width] for w in title.split()):
        if current and len(current) + 1 + len(word) > width:
            lines.append(current)
            current = word
        else:
            current = f"{current} {word}".strip()
    if current:
        lines.append(current)
    if len(lines) > max_lines:
        lines = [*lines[: max_lines - 1], lines[max_lines - 1] + "…"]
    return lines or [""]


def placeholder_svg(title: str, system_id: str) -> bytes:
    color = SYSTEM_COLORS.get(system_id, DEFAULT_COLOR)
    lines = _wrap(title)
    top = 200 - (len(lines) - 1) * 18
    text = "".join(f'<tspan x="150" y="{top + i * 36}">{escape(line)}</tspan>' for i, line in enumerate(lines))
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 300 400" role="img">'
        f'<rect width="300" height="400" fill="{color}"/>'
        '<text fill="#ffffff" font-family="sans-serif" font-size="28" font-weight="600" '
        f'text-anchor="middle">{text}</text></svg>'
    )
    return svg.encode("utf-8")


@dataclass(frozen=True)
class ArtResult:
    body: bytes
    content_type: str
    etag: str
    found: bool
    transient: bool = False  # a placeholder because a source couldn't tell, with no miss recorded: revalidate it
    upload: str | None = None  # an uploaded cover's version (``ArtRow.version``): the art_url ``v`` that names it


def _result(
    body: bytes, content_type: str, found: bool, transient: bool = False, upload: str | None = None
) -> ArtResult:
    return ArtResult(body, content_type, '"' + hashlib.sha256(body).hexdigest()[:16] + '"', found, transient, upload)


@dataclass(frozen=True)
class _Art:
    data: bytes
    content_type: str


# What a source says: art, "no art here" (a miss counts), "couldn't tell" (no miss), or doesn't apply.
_NoArt = Literal["none"]
_Unknown = Literal["unknown"]
_Outcome = _Art | _NoArt | _Unknown | None


class ArtCache:
    def __init__(
        self,
        db: Database,
        registry: DeviceRegistry,
        catalog: Catalog,
        art_dir: Path,
        *,
        http: httpx.AsyncClient,
        online: bool,
        version: str,
        now: Callable[[], datetime] = utcnow,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = anyio.sleep,
        uploads_dir: Path | None = None,
    ) -> None:
        self.db = db
        self.registry = registry
        self.catalog = catalog
        self.art_dir = art_dir
        self.uploads_dir = uploads_dir if uploads_dir is not None else art_dir.with_name("uploads")
        self.uploads = TokenBucket(capacity=UPLOAD_BURST, rate=UPLOAD_PER_SECOND, clock=clock)
        self._http = http  # the caller owns it and closes it
        self._online = online
        self._ua = f"cartridge/{version}"
        self._now = now
        self._clock = clock
        self._bucket = TokenBucket(capacity=1, rate=1, clock=clock, sleep=sleep)
        self._paused_until = 0.0
        self._device_paused: dict[str, float] = {}  # device name -> monotonic time it may be asked again
        self._inflight: dict[str, asyncio.Task[ArtResult]] = {}
        self._shots: dict[tuple[str, str], asyncio.Task[ArtResult | None]] = {}  # (game id, kind) in flight
        self._shot_missed: dict[tuple[str, str], float] = {}  # (game id, kind) -> monotonic time to ask again

    def _stamp(self, at: datetime | None = None) -> str:
        return (at or self._now()).isoformat(timespec="microseconds")

    async def get(self, game_id: str) -> ArtResult | None:
        """Art for a game, or its placeholder; None for an unknown game."""
        if self.db.game(game_id) is None:
            return None
        uploaded = self._uploaded(game_id)  # before joining a resolution: one that started earlier can't know of it
        if uploaded is not None:
            return uploaded
        task = self._inflight.get(game_id)
        if task is None:
            task = asyncio.create_task(self._resolve(game_id))
            self._inflight[game_id] = task
            task.add_done_callback(lambda _: self._inflight.pop(game_id, None))
        return await asyncio.shield(task)

    async def prefetch(self, game_ids: Iterable[str]) -> None:
        gate = asyncio.Semaphore(PREFETCH_CONCURRENCY)

        async def one(game_id: str) -> None:
            async with gate:
                try:
                    if self._needs_fetch(game_id):
                        await self.get(game_id)
                except Exception as exc:
                    log.warning("Art prefetch failed for %s: %s", game_id, type(exc).__name__)

        await asyncio.gather(*(one(g) for g in game_ids))

    async def close(self) -> None:
        tasks = [*self._inflight.values(), *self._shots.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # -- screenshots and title shots (spec 10): their own kind, never a cover --------------------------------------

    def _shot_path(self, game_id: str, kind: str, ext: str) -> Path:
        return self.art_dir / "shots" / kind / game_id[:2] / f"{game_id}.{ext}"

    async def shot(self, game_id: str, kind: str) -> ArtResult | None:
        """A game's screenshot or title shot, from the cache or an online device that has the game; None when there
        is none to give now. ``kind`` must be one of ``SHOT_KINDS`` (the route checks it)."""
        if kind not in SHOT_KINDS:
            raise ValueError(kind)
        for ext in dict.fromkeys(EXTENSIONS.values()):
            try:
                data = self._shot_path(game_id, kind, ext).read_bytes()
            except OSError:
                continue
            content_type = sniff(data)
            if content_type is not None:
                return _result(data, content_type, True)
        key = (game_id, kind)
        if self._clock() < self._shot_missed.get(key, 0.0):
            return None
        task = self._shots.get(key)
        if task is None:
            task = asyncio.create_task(self._fetch_shot(game_id, kind))
            self._shots[key] = task
            task.add_done_callback(lambda _: self._shots.pop(key, None))
        return await asyncio.shield(task)

    async def _fetch_shot(self, game_id: str, kind: str) -> ArtResult | None:
        answered = False  # a device said it has none, so the miss is worth remembering
        for name in self.registry.names():
            target = self.registry.target(name)
            media = self.db.device_media(name, game_id)
            if target is None or media is None or not media.present:
                continue
            if not self.registry.status(name).online or self._clock() < self._device_paused.get(name, 0.0):
                continue
            try:
                image = await target.image(TargetRef(media.media_ref, media.rel_path), kind, SHOT_MAX_SIZE)
            except TargetError:
                self._device_paused[name] = self._clock() + DEVICE_COOL_OFF
                continue
            answered = True
            content_type = sniff(image.data) if image is not None and 0 < len(image.data) <= MAX_BYTES else None
            if image is None or content_type is None:
                continue
            self._keep_shot(game_id, kind, image.data, content_type)
            return _result(image.data, content_type, True)
        if answered:
            self._shot_missed[(game_id, kind)] = self._clock() + SHOT_MISS_SECONDS
        return None

    def _keep_shot(self, game_id: str, kind: str, data: bytes, content_type: str) -> None:
        """Cache a shot under its own kind; a copy under another extension goes, so the new one is what is read."""
        path = self._shot_path(game_id, kind, EXTENSIONS[content_type])
        tmp = path.with_name(f".{path.name}.tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_bytes(data)
            tmp.replace(path)
        except OSError as exc:  # served uncached; the message would carry a server path, so it isn't logged
            log.warning("Could not cache the %s of %s: %s", kind, game_id, type(exc).__name__)
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
            return
        for ext in set(EXTENSIONS.values()) - {path.suffix[1:]}:
            with contextlib.suppress(OSError):
                self._shot_path(game_id, kind, ext).unlink(missing_ok=True)

    def _needs_fetch(self, game_id: str) -> bool:
        if self.db.cover_upload(game_id) is not None:
            return False  # an uploaded cover is served as it is; no source is asked
        row = self.db.art(game_id)
        if row is None:
            return True
        if row.status == "found":
            return not (row.file and (self.art_dir / row.file).is_file()) or self._libretro_art_upgrade_due(
                game_id, row
            )
        return row.retry_after is None or row.retry_after <= self._stamp() or self._miss_retry_due(game_id, row)

    async def _resolve(self, game_id: str) -> ArtResult:
        game = self.db.game(game_id)
        assert game is not None
        row = self.db.art(game_id)
        if row is not None and row.source == "upload":
            row = None  # its file couldn't be read just now: resolve automatically, and never in the cache folder
        if row is not None and row.status == "found" and row.file and row.content_type:
            if self._libretro_art_upgrade_due(game_id, row):
                upgraded = await self._retry_from_device(game_id, game.system_id, row)
                if upgraded is not None:
                    return upgraded
            try:
                return _result((self.art_dir / row.file).read_bytes(), row.content_type, True)
            except OSError:
                pass  # the file is gone: fetch again
        elif row is not None and row.status == "none" and row.retry_after and row.retry_after > self._stamp():
            if self._miss_retry_due(game_id, row):
                retried = await self._retry_from_device(game_id, game.system_id, row)
                if retried is not None:
                    return retried
            return self._placeholder(game.title, game.system_id)

        outcomes: list[_Outcome] = []
        for source, fetch in (("zaparoo", self._from_device), ("libretro", self._from_libretro)):
            outcome = await fetch(game_id, game.system_id)
            if isinstance(outcome, _Art):
                return self._store(game_id, outcome, source)
            outcomes.append(outcome)
        if "none" in outcomes and "unknown" not in outcomes:
            now = self._now()
            self.db.set_art(
                game_id, "none", None, None, "none", self._stamp(now), self._stamp(now + timedelta(days=MISS_DAYS))
            )
            return self._placeholder(game.title, game.system_id)
        return self._placeholder(game.title, game.system_id, transient=True)

    def _uploaded(self, game_id: str) -> ArtResult | None:
        """The uploaded cover this game shows, if any. A row whose file is gone is dropped with one warning (no
        path), and the next candidate, then the automatic chain, takes over."""
        while (row := self.db.cover_upload(game_id)) is not None:
            assert row.file is not None and row.content_type is not None
            try:
                data = (self.uploads_dir / row.file).read_bytes()
            except FileNotFoundError:
                log.warning("The uploaded cover for %s is missing; showing the automatic cover.", row.game_id)
                self.db.delete_upload(row.game_id)
                continue
            except OSError as exc:  # unreadable but there: keep the row, serve the automatic cover for now
                log.warning("Could not read the uploaded cover for %s: %s", row.game_id, type(exc).__name__)
                return None
            return _result(data, row.content_type, True, upload=row.version)
        return None

    def store_upload(self, game_id: str, data: bytes, content_type: str) -> None:
        """Keep a cover someone uploaded (checked by the caller) as the game's own; it replaces the row it had.

        The file name comes from the game id and the type alone. A previous upload under another extension is
        removed, and so is the game's automatic cache file, which the upload row no longer names.
        """
        before = self.db.art(game_id)
        rel = f"{game_id[:2]}/{game_id}.{EXTENSIONS[content_type]}"
        path = self.uploads_dir / rel
        tmp = path.with_name(f".{path.name}.tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_bytes(data)
            tmp.replace(path)
        except OSError:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
            raise
        self.db.set_upload(game_id, rel, content_type, self._stamp())
        if before is not None and before.file:
            old = (self.uploads_dir if before.source == "upload" else self.art_dir) / before.file
            if old != path:
                with contextlib.suppress(OSError):
                    old.unlink(missing_ok=True)

    def remove_upload(self, game_id: str) -> bool:
        """Delete a game's own uploaded cover, file and row; False when it has none. The next request resolves
        automatically (or shows another member's upload)."""
        row = self.db.delete_upload(game_id)
        if row is None:
            return False
        if row.file:
            with contextlib.suppress(OSError):
                (self.uploads_dir / row.file).unlink(missing_ok=True)
        return True

    def _device_reports_cover_since(self, game_id: str, since: str) -> bool:
        """An online device that has the game said ``has_cover`` in a sync that ran after ``since``.

        A sync stamps its rows with its start time, so "after" means the answer is newer than the lookup that
        found nothing (or only libretro art): one sync allows one retry, however many requests follow.
        """
        for name in self.registry.names():
            media = self.db.device_media(name, game_id)
            if media is None or not media.present or media.has_cover is not True or media.synced_at <= since:
                continue
            if self.registry.status(name).online:
                return True
        return False

    def _miss_retry_due(self, game_id: str, row: ArtRow) -> bool:
        """A remembered miss is retried before it expires when a device now reports a cover for the game."""
        return row.status == "none" and self._device_reports_cover_since(game_id, row.fetched_at)

    def _libretro_art_upgrade_due(self, game_id: str, row: ArtRow) -> bool:
        """The one rule that replaces cached art by the device's: libretro art, once a device reports a cover.

        Art from any other source stays: a device's own is final, and art someone chose is never replaced.
        """
        return (
            row.status == "found"
            and row.source == "libretro"
            and self._device_reports_cover_since(game_id, row.fetched_at)
        )

    async def _retry_from_device(self, game_id: str, system_id: str, row: ArtRow) -> ArtResult | None:
        """Ask the devices alone (libretro already answered). None when they have nothing, so the caller serves
        what it had; the attempt is stamped so the next request doesn't repeat it before the next sync."""
        outcome = await self._from_device(game_id, system_id)
        if isinstance(outcome, _Art):
            return self._store(game_id, outcome, "zaparoo")
        if outcome != "unknown":  # a device that couldn't answer is asked again once its cool-off ends
            status: Literal["found", "none"] = "found" if row.status == "found" else "none"
            self.db.set_art(game_id, row.source, row.file, row.content_type, status, self._stamp(), row.retry_after)
        return None

    @staticmethod
    def _placeholder(title: str, system_id: str, transient: bool = False) -> ArtResult:
        return _result(placeholder_svg(title, system_id), "image/svg+xml", False, transient)

    def _store(self, game_id: str, art: _Art, source: str) -> ArtResult:
        before = self.db.art(game_id)
        rel = f"{game_id[:2]}/{game_id}.{EXTENSIONS[art.content_type]}"
        path = self.art_dir / rel
        tmp = path.with_name(f".{path.name}.tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_bytes(art.data)
            tmp.replace(path)
        except OSError as exc:  # serve it uncached; the message would carry a server path, so don't log it
            log.warning("Could not cache art for %s: %s", game_id, type(exc).__name__)
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
            return _result(art.data, art.content_type, True)
        if not self.db.set_art(game_id, source, rel, art.content_type, "found", self._stamp(), None):
            # Someone uploaded a cover while this resolution ran: it stands, and this copy isn't kept.
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)
            return _result(art.data, art.content_type, True)
        # An upgrade that changed the extension. ``before`` can't be an upload (set_art just replaced it), but say so:
        # an upload's file is never this cache's to delete.
        if before is not None and before.source != "upload" and before.file and before.file != rel:
            with contextlib.suppress(OSError):
                (self.art_dir / before.file).unlink(missing_ok=True)
        return _result(art.data, art.content_type, True)

    async def _from_device(self, game_id: str, system_id: str) -> _Outcome:
        asked = False
        denied = False  # a device that has it and says it holds no cover
        unreachable = False  # a device that has it but is offline might hold art
        for name in self.registry.names():
            target = self.registry.target(name)
            media = self.db.device_media(name, game_id)
            if target is None or media is None or not media.present:
                continue
            if media.has_cover is False:  # unknown (None) still means ask
                denied = True
                continue
            if not self.registry.status(name).online or self._clock() < self._device_paused.get(name, 0.0):
                unreachable = True
                continue
            try:
                image = await target.artwork(TargetRef(media.media_ref, media.rel_path), MAX_SIZE)
            except TargetError:
                unreachable = True  # timed out or dropped: it couldn't say whether it has art
                self._device_paused[name] = self._clock() + DEVICE_COOL_OFF  # don't pile a grid page onto it
                continue
            asked = True
            if image is not None and image.content_type in EXTENSIONS and 0 < len(image.data) <= MAX_BYTES:
                return _Art(image.data, image.content_type)
        if unreachable:
            return "unknown"
        return "none" if asked or denied else None

    async def _from_libretro(self, game_id: str, system_id: str) -> _Outcome:
        if not self._online:
            return None
        rel_path = self._any_rel_path(game_id)
        url = libretro_url(system_id, rel_path) if rel_path else None
        if url is None:
            return None
        if self._clock() < self._paused_until:
            return "unknown"
        try:
            await self._bucket.acquire(timeout=ACQUIRE_TIMEOUT)
        except TimeoutError:
            return "unknown"  # too many waiting; the next request tries again
        if self._clock() < self._paused_until:  # a 429 or an outage landed while this one queued
            return "unknown"
        headers = {"User-Agent": self._ua, "Accept-Encoding": "identity"}
        try:
            # Whole-request cap: httpx's timeout is per read, so a slow trickle would otherwise never end.
            with anyio.fail_after(TOTAL_TIMEOUT):
                async with self._http.stream(
                    "GET", url, headers=headers, follow_redirects=False, timeout=REQUEST_TIMEOUT
                ) as resp:
                    return await self._read(resp)
        except (httpx.HTTPError, TimeoutError) as exc:
            log.warning("libretro request failed: %s", type(exc).__name__)
            self._pause(DEFAULT_PAUSE)
            return "unknown"

    def _pause(self, seconds: float) -> None:
        self._paused_until = max(self._paused_until, self._clock() + seconds)

    async def _read(self, resp: httpx.Response) -> _Outcome:
        status = resp.status_code
        if status == 429:
            self._pause(_retry_after(resp))
            return "unknown"
        if status >= 500:
            self._pause(DEFAULT_PAUSE)
            return "unknown"
        if status == 200:
            content_type = resp.headers.get("content-type", "").split(";")[0].strip().lower()
            declared = resp.headers.get("content-length", "")
            if content_type not in EXTENSIONS or (declared.isdigit() and int(declared) > MAX_BYTES):
                return "none"
            body = bytearray()
            async for chunk in resp.aiter_bytes():
                body += chunk
                if len(body) > MAX_BYTES:
                    return "none"
            return _Art(bytes(body), content_type) if body else "none"
        # 404, and 3xx (redirects are never followed) are definitive; any other status is a shrug.
        return "none" if status == 404 or 300 <= status < 400 else "unknown"

    def _any_rel_path(self, game_id: str) -> str | None:
        rows = [m for n in self.registry.names() if (m := self.db.device_media(n, game_id)) is not None]
        rows.sort(key=lambda m: not m.present)
        return rows[0].rel_path if rows else None


def _retry_after(resp: httpx.Response) -> float:
    try:
        seconds = float(resp.headers.get("retry-after", ""))
    except ValueError:
        return DEFAULT_PAUSE
    return seconds if 0 <= seconds < float("inf") else DEFAULT_PAUSE
