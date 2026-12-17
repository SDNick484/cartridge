"""ZaparooTarget: the LaunchTarget for a MiSTer or a Batocera machine running Zaparoo Core, on top of ZaparooClient.

Notes on behaviour worth knowing:
- ``media.started`` may arrive before or after the ``run`` reply (not guaranteed), so now-playing is
  driven only by notifications and ``media.active``, never by the reply. A generation counter stops a
  slow ``media.active`` read from overwriting a newer notification.
- A game's ``rel_path`` comes from Core's ``relativePath`` (minus its leading ``<system id>/`` segment, so it
  is relative to the system folder), or from the absolute path when the device config says its share is
  mounted elsewhere (``strip_prefixes``). ``launch`` recomputes it from ``media.meta`` and compares, so a ref
  from before a reindex is caught as stale.
- Some arcade subsystem rows (CPS1, CPS2, ...) carry no ``relativePath``: they are a second listing of a file
  that is also indexed under ``Arcade``. ``catalog`` leaves them out once it has seen the twin.
- Systems in ``EXCLUDED_SYSTEMS`` (MiSTer scripts) are neither listed by ``catalog`` nor launched by ``launch``,
  unless the device config lists them in ``include_systems``.
- Zaparoo errors during ``catalog``/``history``/``systems`` propagate: a half-read catalog must fail the sync.
- A row's ``tags`` become a ``GameMeta`` (``parse_tags``): year, players, developer, top-level genres and arcade
  boards. Unknown tag types, odd values and rows without tags give empty fields, never an error (Batocera may send
  none at all).
- The platform changes only wording (the setup hint, "core" or "emulator") and, through config, the default
  ``strip_prefixes`` (Batocera's ROM root). Every call is the same on both platforms (spec 11).
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import logging
import re
from collections.abc import AsyncIterator, Callable
from pathlib import PurePosixPath
from typing import Any, Literal

from ..config import DeviceConfig
from ..ids import normalize_rel_path, rel_path_from_abs, strip_system_prefix
from ..tasks import stop_task
from ..zaparoo_client import (
    RUN_TIMEOUT,
    EncryptionRequired,
    ZaparooClient,
    ZaparooError,
    ZaparooTimeout,
    ZaparooUnavailable,
)
from .base import (
    Blocked,
    CatalogEntry,
    DeviceBusy,
    DeviceState,
    DeviceStatus,
    EventKind,
    GameMeta,
    Gone,
    HistoryEntry,
    Image,
    LaunchError,
    LaunchFailed,
    LaunchTarget,
    LaunchTimeout,
    MediaAbout,
    NowPlaying,
    Offline,
    StaleRef,
    SystemAvailability,
    TargetError,
    TargetEvent,
    TargetRef,
)

log = logging.getLogger(__name__)

SETUP_HINT = 'See the README section "Install Zaparoo Core on a MiSTer".'
SETUP_HINTS: dict[str, str] = {
    "mister": SETUP_HINT,
    "batocera": 'See the README section "Batocera".',
}
# What runs a system on each platform, for the sentence after a launch_repair.
RUNNER_NOUN: dict[str, str] = {"mister": "core", "batocera": "emulator"}
SEARCH_PAGE = 500
META_BATCH = 100
STOP_WAIT = 5.0  # ASSUMPTION Z-STOP-MENU: stop is followed by media.stopped (or an empty media.active) this fast
STOP_POLL = 0.5
# Systems Zaparoo indexes that aren't games (MiSTer shell scripts); lower case, compared without regard to case.
# A device re-admits one with `include_systems` (spec 7.1, 9).
EXCLUDED_SYSTEMS = frozenset({"script"})
COVER_TYPES = ["boxart", "cover"]
# Tag text kept from a row: short, no control characters, no path separators, so none can carry a path (spec 9.1).
_TAG_TEXT = re.compile(r"[^\x00-\x1f\x7f/\\]{1,64}")
_YEAR = re.compile(r"([12][0-9]{3})(?![0-9])")
YEARS = range(1940, 2101)
MAX_PLAYERS = 99


class ZaparooTarget:
    platform: Literal["mister", "batocera"]

    def __init__(self, config: DeviceConfig, client: ZaparooClient | None = None) -> None:
        self.name = config.name
        self.model = config.model
        self.platform = config.platform
        self._label = config.label
        self._strip = config.strip_prefixes
        self._excluded = EXCLUDED_SYSTEMS - {s.lower() for s in config.include_systems}
        setup_hint = SETUP_HINTS.get(config.platform, SETUP_HINT)
        self._client = client or ZaparooClient(config.label, config.host, config.port, setup_hint=setup_hint)
        self._listeners: list[Callable[[TargetEvent], None]] = []
        self._now_playing: NowPlaying | None = None
        self._gen = 0  # bumped whenever now-playing may have changed, to discard stale media.active reads
        self._stops = 0  # media.stopped notifications seen
        self._tasks: set[asyncio.Task[None]] = set()
        self._client.add_listener(self._on_notification)
        self._client.add_state_listener(self._on_state)

    # --- lifecycle and status --------------------------------------------------------------------
    async def start(self) -> None:
        await self._client.start()

    async def close(self) -> None:
        for task in list(self._tasks):
            await stop_task(task, 1.0, f"Zaparoo refresh for {self._label}")
        await self._client.stop()

    def status(self) -> DeviceStatus:
        c = self._client
        state: DeviceState
        message: str | None
        if not c.tried.is_set():
            state, message = "connecting", f"Still connecting to {self._label}."
        elif c.needs_pairing:
            state, message = "needs_pairing", self._pairing_message()
        elif c.connected:
            state, message = "online", None
        else:
            state = "offline"
            message = c.error or f"No answer from {self._label}: is it on and on the network?"
        return DeviceStatus(state, message, c.version, self._now_playing if state == "online" else None)

    def _pairing_message(self) -> str:
        return (
            f"{self._label} needs pairing: Zaparoo's encryption is on and Cartridge can't pair yet. "
            "Turn encryption off in Zaparoo's config (see the README)."
        )

    def _unreachable(self) -> str:
        if self._client.needs_pairing:  # the client dropped the socket, so its own error text has no label
            return self._pairing_message()
        return self._client.error or f"No answer from {self._label}: is it on and on the network?"

    async def _read(self, method: str, params: dict[str, Any] | None = None, *, error_is_none: bool = False) -> Any:
        """A client call for the read methods: Zaparoo's exceptions become TargetError sentences.

        With ``error_is_none``, an error reply from Core returns None instead: the device answered, just not with data.
        """
        label = self._label
        try:
            return await self._client.call(method, params)
        except EncryptionRequired as exc:
            raise TargetError(self._pairing_message()) from exc
        except ZaparooUnavailable as exc:
            raise TargetError(self._unreachable()) from exc
        except ZaparooTimeout as exc:
            raise TargetError(f"{label} didn't answer in time; try again in a moment.") from exc
        except ZaparooError as exc:
            if error_is_none:
                return None
            log.warning("%s: %s failed: %s", self.name, method, exc)
            raise TargetError(f"{label} couldn't answer a request ({method}); the server log has details.") from exc

    def subscribe(self, listener: Callable[[TargetEvent], None]) -> None:
        self._listeners.append(listener)

    def _emit(self, kind: EventKind) -> None:
        for listener in list(self._listeners):
            try:
                listener(TargetEvent(self.name, kind))
            except Exception:  # a subscriber's bug must not break the device
                log.exception("%s: event listener failed on %s", self.name, kind)

    def _on_state(self, up: bool) -> None:
        self._gen += 1
        if up:
            task = asyncio.create_task(self._refresh_active(), name=f"zaparoo active {self.name}")
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        else:
            self._now_playing = None
            self._emit("status")

    async def _refresh_active(self) -> None:
        gen = self._gen
        try:
            active = await self._client.call("media.active")
        except (ZaparooError, ZaparooTimeout, ZaparooUnavailable) as exc:
            log.warning("%s: couldn't read the active game: %s", self.name, exc)
            active = None
        if gen == self._gen:  # a notification since means this read is stale
            self._now_playing = _now_playing(active)
        self._emit("status")

    def _on_notification(self, method: str, params: dict[str, Any]) -> None:
        if method == "media.started":
            self._gen += 1
            self._now_playing = _now_playing(params)
            self._emit("media.started")
        elif method == "media.stopped":
            self._gen += 1
            self._stops += 1
            self._now_playing = None
            self._emit("media.stopped")
        elif method == "media.indexing" and params.get("indexing") is False:  # ASSUMPTION Z-INDEXING
            self._emit("indexing.finished")

    # --- reading the library ---------------------------------------------------------------------
    async def systems(self) -> list[SystemAvailability]:
        systems = (await self._read("systems", {"all": True})).get("systems") or []
        launchers = (await self._read("launchers")).get("launchers") or []
        runnable = {str(ln.get("systemId", "")).lower() for ln in launchers if ln.get("available")}
        return [
            SystemAvailability(
                system_id=s["id"],
                name=s.get("name") or s["id"],
                manufacturer=s.get("manufacturer") or None,
                release_date=s.get("releaseDate") or None,
                available=str(s["id"]).lower() in runnable,
                media_count=int(s.get("mediaCount") or 0),
            )
            for s in systems
        ]

    def _rel_path(self, abs_path: str, relative: object, system_id: str | None) -> str | None:
        # Configured prefixes override relativePath outright: mixing the two would split one game's id (spec 6.2).
        if self._strip:
            return rel_path_from_abs(abs_path, self._strip) or None
        if isinstance(relative, str) and relative:
            # ASSUMPTION C-RELPATH: relativePath is `<system id>/<path inside the system folder>`
            if system_id is None:
                return normalize_rel_path(relative) or None
            return strip_system_prefix(relative, system_id) or None
        return None

    async def catalog(self) -> AsyncIterator[CatalogEntry]:
        skipped = usable = 0
        listed: dict[str, set[str]] = {}  # normalized path -> the systems it was yielded under
        unlisted: list[tuple[str, str]] = []  # (system id, normalized path) of rows with no usable relative path
        systems = (await self._read("systems", {"all": True})).get("systems") or []
        for system in systems:
            if int(system.get("mediaCount") or 0) <= 0 or str(system["id"]).lower() in self._excluded:
                continue
            cursor: str | None = None
            while True:
                params: dict[str, Any] = {"systems": [system["id"]], "maxResults": SEARCH_PAGE}
                if cursor is not None:
                    params["cursor"] = cursor
                result = await self._read("media.search", params)
                rows = [r for r in result.get("results") or [] if isinstance(r, dict) and "mediaId" in r]
                relatives = await self._relative_paths(rows)
                for row in rows:
                    abs_path = str(row.get("path") or "")
                    # ASSUMPTION Z-BATO-SYSTEMS: Core on Batocera names systems as on MiSTer (`Genesis` for `megadrive`)
                    sys_id = _row_system(row) or str(system["id"])
                    rel = self._rel_path(abs_path, relatives.get(row["mediaId"]), sys_id)
                    key = normalize_rel_path(abs_path)
                    if rel is None:
                        unlisted.append((sys_id, key))
                        continue
                    usable += 1
                    listed.setdefault(key, set()).add(sys_id)
                    yield CatalogEntry(
                        system_id=sys_id,
                        title=str(row.get("name") or PurePosixPath(rel).stem),
                        rel_path=rel,
                        abs_path=abs_path,
                        ref=TargetRef(str(row["mediaId"]), rel),
                        # ASSUMPTION Z-HASCOVER: `hasCover` says whether `media.image` has art for the row
                        has_cover=row["hasCover"] if isinstance(row.get("hasCover"), bool) else None,
                        meta=parse_tags(row.get("tags")),
                    )
                cursor = (result.get("pagination") or {}).get("nextCursor")
                if not cursor:
                    break
        # Systems come in the order Core lists them, so a subsystem row can precede its twin: decide only now.
        aliases = 0
        for sys_id, key in unlisted:
            if key and listed.get(key, set()) - {sys_id}:
                aliases += 1
            else:
                skipped += 1
        if aliases:
            log.info(
                "%s: %d rows are a second listing of a file already listed under another system "
                "(arcade subsystems); left out",
                self._label,
                aliases,
            )
        if skipped and not usable:
            raise TargetError(
                f"{self._label} reported {skipped} games but none had a usable path; "
                "check strip_prefixes in devices.yaml (see README)."
            )
        if skipped:
            log.warning(
                "%s: skipped %d games with no usable relative path (check strip_prefixes)", self._label, skipped
            )

    async def _relative_paths(self, rows: list[dict[str, Any]]) -> dict[Any, str | None]:
        """relativePath per mediaId: from the search row, or media.meta in batches for rows lacking it.

        With strip_prefixes the path comes from the absolute path, so no lookup is needed.
        """
        found: dict[Any, str | None] = {r["mediaId"]: r.get("relativePath") for r in rows}
        need = [] if self._strip else [mid for mid, rel in found.items() if not rel]
        for i in range(0, len(need), META_BATCH):
            batch = need[i : i + META_BATCH]
            result = await self._read("media.meta", {"items": [{"mediaId": m} for m in batch]})
            for item in result.get("items") or []:
                media = item.get("media") if isinstance(item, dict) else None
                if isinstance(media, dict):
                    found[item.get("mediaId")] = media.get("relativePath")
        return found

    async def artwork(self, ref: TargetRef, max_size: int) -> Image | None:
        return await self._image(ref, COVER_TYPES, max_size)

    async def image(self, ref: TargetRef, kind: str, max_size: int) -> Image | None:
        # ASSUMPTION Z-IMAGE-TYPES: media.image answers with the one type asked for, or with nothing
        return await self._image(ref, [kind], max_size)

    async def about(self, ref: TargetRef) -> MediaAbout | None:
        """The description and picture kinds ``media.meta`` gives for a game; None when the ref is stale."""
        try:
            media_id = int(ref.token)
        except ValueError:
            return None
        result = await self._read("media.meta", {"mediaId": media_id}, error_is_none=True)
        media = result.get("media") if isinstance(result, dict) else None
        if not isinstance(media, dict) or ref.rel_path not in self._current_rel_paths(media):
            return None  # Core doesn't know the id, or it names another file since a reindex
        found = media.get("title")
        title: dict[str, Any] = found if isinstance(found, dict) else {}
        # ASSUMPTION Z-META-ABOUT: the text is title.properties["property:description"], and the picture kinds are
        # `availableImageTypes` (on the media, or on its title)
        description = _property(title.get("properties"), "property:description")
        kinds = media.get("availableImageTypes", title.get("availableImageTypes"))
        types = tuple(k.strip().lower() for k in kinds if isinstance(k, str)) if isinstance(kinds, list) else ()
        return MediaAbout(description, types)

    async def _image(self, ref: TargetRef, kinds: list[str], max_size: int) -> Image | None:
        try:
            media_id = int(ref.token)
        except ValueError:
            return None
        # A device that couldn't answer raises TargetError: it can't say there's no art.
        result = await self._read(
            "media.image",
            {"mediaId": media_id, "imageTypes": kinds, "maxSize": max_size, "delivery": "inline"},
            error_is_none=True,
        )
        # ASSUMPTION Z-IMAGE: no art comes back as an error or as empty data
        data = result.get("data") if isinstance(result, dict) else None
        if not isinstance(data, str) or not data:
            return None
        try:
            raw = base64.b64decode(data, validate=True)
        except (binascii.Error, ValueError):
            return None
        return Image(raw, str(result.get("contentType") or "image/webp")) if raw else None

    async def history(
        self, limit: int, *, pages: int = 1, caught_up: Callable[[list[HistoryEntry]], bool] | None = None
    ) -> list[HistoryEntry]:
        out: list[HistoryEntry] = []
        cursor: str | None = None
        for _ in range(max(1, pages)):
            # ASSUMPTION Z-HISTORY-PAGES: without distinctMedia every session comes back, in pages by cursor
            params: dict[str, Any] = {"limit": limit}
            if cursor is not None:
                params["cursor"] = cursor
            result = await self._read("media.history", params)
            page = [
                HistoryEntry(
                    system_id=str(e.get("systemId") or ""),
                    media_name=str(e.get("mediaName") or ""),
                    abs_path=e.get("mediaPath") or None,
                    started_at=str(e["startedAt"]),
                    play_time=int(e.get("playTime") or 0),
                    # ASSUMPTION Z-HISTORY-RUNNING: a session still running has no endedAt
                    ended_at=str(e["endedAt"]) if e.get("endedAt") else None,
                )
                for e in result.get("entries") or []
                if isinstance(e, dict) and e.get("startedAt")
            ]
            out.extend(page)
            pagination = result.get("pagination") or {}
            following = pagination.get("nextCursor")
            if not page or not pagination.get("hasNextPage") or not isinstance(following, str) or following == cursor:
                break
            if caught_up is not None and caught_up(page):
                break
            cursor = following
        return out

    # --- launching -------------------------------------------------------------------------------
    async def launch(self, ref: TargetRef, *, replace: bool = False) -> None:
        label = self._label
        stale = StaleRef(f"{label}'s game list has changed since the last sync; sync again.")
        try:
            media_id = int(ref.token)
        except ValueError:
            raise stale from None
        try:
            media = (await self._client.call("media.meta", {"mediaId": media_id})).get("media") or {}
        except EncryptionRequired:
            raise Offline(self._pairing_message()) from None
        except ZaparooError:
            raise stale from None  # Core answered, and doesn't know this id
        except ZaparooTimeout:
            raise LaunchTimeout(f"{label} didn't answer in time; try again.") from None
        except ZaparooUnavailable:
            raise self._offline() from None
        if self._is_excluded(media):  # a ref from before the upgrade, or from a config that has since changed
            raise Blocked(
                f"{label} lists this as a script, not a game, and Cartridge doesn't launch scripts. "
                "To allow them, add the system to include_systems for this device in devices.yaml."
            )
        if ref.rel_path not in self._current_rel_paths(media):
            raise stale
        if media.get("isMissing"):
            raise Gone(f"The file is gone from {label}; sync again.")
        zap_script = media.get("zapScript")
        if not isinstance(zap_script, str) or not zap_script:
            raise LaunchFailed(
                f"{label} has no way to start this game; sync again, and reindex on the device if it persists."
            )
        if replace and self._now_playing is not None:
            await self.return_to_menu()
        try:
            # ASSUMPTION Z-RUN-WAITS: the reply comes after the launch finished (Core waits up to 30 s)
            # ASSUMPTION Z-BATO-RUN: on Batocera too, with the game started under EmulationStation
            await self._client.call("run", {"text": zap_script}, timeout=RUN_TIMEOUT)
        except ZaparooError as exc:
            raise self._run_failure(exc) from None
        except ZaparooTimeout:
            raise LaunchTimeout(f"{label} didn't confirm the launch in time; it may still be starting.") from None
        except ZaparooUnavailable:
            raise self._offline() from None

    def _is_excluded(self, media: dict[str, Any]) -> bool:
        """Whether a ``media.meta`` answer is of an excluded system (else judged by its relativePath prefix)."""
        relative = media.get("relativePath")
        first = relative.partition("/")[0] if isinstance(relative, str) else ""
        return (_meta_system(media) or first).lower() in self._excluded

    def _current_rel_paths(self, media: dict[str, Any]) -> set[str | None]:
        """The rel_path(s) a ``media.meta`` answer stands for, to compare with the one a ref was issued for.

        With the row's system id known it is exactly one. When ``media.meta`` doesn't say which system the row
        belongs to, both readings of ``relativePath`` are accepted: as sent, and without its first segment.
        """
        path, relative = str(media.get("path") or ""), media.get("relativePath")
        system_id = _meta_system(media)
        if system_id is not None or self._strip:
            return {self._rel_path(path, relative, system_id)}
        as_sent = self._rel_path(path, relative, None)
        return {as_sent, (as_sent or "").partition("/")[2] or None}

    def _offline(self) -> Offline:
        if self._client.needs_pairing:
            return Offline(self._pairing_message())
        return Offline(f"{self._label} isn't reachable right now: is it on and on the network?")

    def _run_failure(self, exc: ZaparooError) -> LaunchError:
        label = self._label
        match exc.category:
            case "media_not_found":
                return Gone(f"The file is gone from {label}; sync again.")
            case "busy":
                return DeviceBusy(f"{label} is busy starting something else; wait a moment and try again.")
            case "blocked":
                return Blocked(f"{label} won't launch this right now (a Zaparoo play limit or rule blocked it).")
            case "timeout":
                return LaunchTimeout(f"{label} took too long to launch this; it may still be starting.")
            case "launch_repair":
                log.debug("%s: launch_repair reason: %r", self.name, exc.reason)  # Core's string may carry paths
                runner = RUNNER_NOUN.get(self.platform, "core")
                return LaunchFailed(
                    f"{label} couldn't start this game; check that its {runner} is installed.", exc.reason
                )
        log.warning("%s: run failed: %s", self.name, exc)
        return LaunchFailed(f"{label} couldn't start this game; the server log has details.", exc.reason)

    async def return_to_menu(self) -> None:
        label = self._label
        stops = self._stops
        try:
            await self._client.call("stop")  # ASSUMPTION Z-BATO-RUN: on Batocera, back to EmulationStation
            async with asyncio.timeout(STOP_WAIT):  # ASSUMPTION Z-STOP-MENU
                while self._stops == stops:
                    if await self._client.call("media.active") is None:
                        self._now_playing = None
                        return
                    await asyncio.sleep(STOP_POLL)
        except TimeoutError:
            raise LaunchTimeout(f"{label} didn't return to its menu in time; try again.") from None
        except ZaparooTimeout:
            raise LaunchTimeout(f"{label} didn't answer in time; try again.") from None
        except ZaparooUnavailable:
            raise self._offline() from None
        except ZaparooError:
            raise LaunchFailed(f"{label} couldn't return to its menu; the server log has details.") from None


def _tag_text(value: object) -> str | None:
    """A tag's value or label as kept: stripped, short, and with no character that could make it a path."""
    if not isinstance(value, str):
        return None
    text = " ".join(value.split())
    return text if _TAG_TEXT.fullmatch(text) else None


def _humanize(value: str) -> str:
    """A label for a tag value that came without one: `beat-em-up` reads `Beat em up`."""
    text = " ".join(value.replace("-", " ").replace("_", " ").split())
    return text[:1].upper() + text[1:]


def parse_tags(tags: object) -> GameMeta:
    """What a media.search row's ``tags`` say (spec 7.1): ``[{"type", "tag", "label"?}, ...]``.

    - ``year``: the first four-digit year from 1940 to 2100 (``1991``, ``1991-05``).
    - ``players``: the largest numeric ``players`` tag; words such as ``simultaneous`` are ignored.
    - ``developer``: the first one, by its label when it has one.
    - ``genre``: top-level only, so ``shmup:v`` counts as ``shmup``; labelled by a top-level tag's own label.
    - ``arcadeboard``: the value as sent, labelled by its label when it has one.

    Anything else (unknown types, a missing or malformed list, values with a path separator) is ignored.
    """
    # ASSUMPTION Z-TAGS: rows carry `tags` as {"type", "tag", "label"?}, with the year, players, genre, developer and
    # arcadeboard values in the shapes above
    year: int | None = None
    players: int | None = None
    developer: str | None = None
    genres: dict[str, str] = {}
    boards: dict[str, str] = {}
    for tag in tags if isinstance(tags, list) else []:
        if not isinstance(tag, dict):
            continue
        kind, value, label = tag.get("type"), _tag_text(tag.get("tag")), _tag_text(tag.get("label"))
        if not isinstance(kind, str) or value is None:
            continue
        if kind == "year" and year is None:
            found = _YEAR.match(value)
            if found and int(found.group(1)) in YEARS:
                year = int(found.group(1))
        elif kind == "players" and value.isascii() and value.isdigit():
            count = int(value)
            if 1 <= count <= MAX_PLAYERS:
                players = max(players or 0, count)
        elif kind == "developer" and developer is None:
            developer = label or value
        elif kind == "genre":
            top, sep, _ = value.partition(":")
            key = top.strip().lower()
            if not key:
                continue
            if not sep and label:
                genres[key] = label  # the top-level tag's own label wins over a made-up one
            else:
                genres.setdefault(key, _humanize(key))
        elif kind == "arcadeboard":
            board = value.lower()
            if label or board not in boards:
                boards[board] = label or value
    return GameMeta(year, players, developer, tuple(genres.items()), tuple(boards.items()))


def _property(properties: object, key: str) -> str | None:
    """One text property of a media.meta title: a dict keyed by name, or a list of {key|type, value|text}."""
    found: object = None
    if isinstance(properties, dict):
        found = properties.get(key)
    elif isinstance(properties, list):
        found = next(
            (p for p in properties if isinstance(p, dict) and key in (p.get("key"), p.get("type"), p.get("name"))), None
        )
    if isinstance(found, dict):
        found = next((found[k] for k in ("value", "text", "description") if isinstance(found.get(k), str)), None)
    return found if isinstance(found, str) and found.strip() else None


def _row_system(row: dict[str, Any]) -> str | None:
    """The system id of a media.search row: ``system.id``, as seen on hardware, else ``systemId``."""
    # ASSUMPTION Z-SEARCH-FIELDS: rows carry the system as `system.id`, not `systemId`
    system = row.get("system")
    found = system.get("id") if isinstance(system, dict) else None
    return str(found or row.get("systemId") or "") or None


def _meta_system(media: dict[str, Any]) -> str | None:
    """The system id in a media.meta answer, if it says (flat, or under ``title``); None otherwise."""
    title = media.get("title")
    for holder in (media, title if isinstance(title, dict) else {}):
        found = _row_system(holder)
        if found:
            return found
    return None


def _now_playing(active: object) -> NowPlaying | None:
    if not isinstance(active, dict) or not active:
        return None
    return NowPlaying(
        system_id=str(active.get("systemId") or ""),
        media_name=str(active.get("mediaName") or ""),
        abs_path=active.get("mediaPath") or None,
        started_at=active.get("started") or active.get("startedAt") or None,
    )


_conforms: type[LaunchTarget] = ZaparooTarget  # mypy checks the Protocol here
