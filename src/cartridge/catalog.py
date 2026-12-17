"""Syncs each device's Zaparoo index into SQLite (spec 7.1).

A run reads the device first (systems, then every catalog page) and only then applies it in a single
transaction, so a socket that drops mid-page leaves the catalog exactly as it was and the run is
recorded ``failed`` with the target's sentence. Reading before the transaction also keeps the shared
connection from being held open across awaits. Every row a run touches is stamped with the run's
start time and ``mark_missing`` flips rows carrying any other stamp (no clock ordering involved).
Timestamps are UTC ISO-8601 with microseconds.

The same class also ingests each device's play history, resolves what is playing to a catalog game,
and answers the catalog queries the API serves, so every caller sees one game the same way.

Versions of a game (spec 6.2) are placed by ``regroup``, inside each run's transaction after
``mark_missing`` (presence decides which members are offered) and once when the catalog is built,
so a database migrated from before grouping is grouped even while every device is offline.
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
import time
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import PurePosixPath
from typing import Literal

from cartridge.db import (
    AboutRow,
    ArtRow,
    Database,
    Facets,
    GameFilter,
    GameRow,
    GroupingRow,
    GroupPlay,
    HistoryRow,
    LibraryDeviceCount,
    LibrarySystemCount,
    PlayedTile,
    RatedTile,
)
from cartridge.events import EventHub
from cartridge.ids import game_id
from cartridge.ratelimit import KeyedTokenBucket
from cartridge.registry import DeviceRegistry
from cartridge.targets.base import CatalogEntry, HistoryEntry, LaunchTarget, SystemAvailability, TargetError, TargetRef
from cartridge.variants import Member, arrange, group_key

log = logging.getLogger(__name__)

HISTORY_LIMIT = 100  # sessions asked for per page (Core's most)
HISTORY_PAGES = 20  # pages read per ingest at most: 2000 sessions
PERIOD_DAYS: dict[str, int | None] = {"7d": 7, "30d": 30, "all": None}  # the periods stats are asked over
STATS_TOP = 10  # rows in each top list
STATS_SYSTEMS = 50
STATS_RECENT = 10  # last sessions
CONTINUE_LIMIT = 8  # tiles in the Continue playing row
RATINGS_TOP = 10  # rows in the top rated list
RATINGS_REVISIT = 10  # rows in the "go back to" list
REVISIT_MIN_HALF_STARS = 8  # four stars
REVISIT_DAYS = 90  # not played for this long
PLAY_RECENT = 5  # sessions listed in a game's own play history
SYNC_NOW_BURST = 1
SYNC_NOW_REFILL_PER_SECOND = 1 / 60
SHOT_KINDS = ("screenshot", "titleshot")  # the pictures a sheet shows besides the cover (spec 10)
DESCRIPTION_MAX = 1200  # characters of a description a sheet shows; a longer one is cut at a word
ABOUT_FRESH_DAYS = 7  # a stored description is asked for again after this long, when a device is on
# An absolute path of two or more segments (`/media/fat/games/x`), which a description never needs to show.
_PATH = re.compile(r"(?<![\w/])/(?:[^\s/]+/)+[^\s/]*")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def clean_description(text: str | None, paths: Sequence[str] = ()) -> str | None:
    """A device's description as a sheet shows it: plain text (it is set as text, never as HTML), no control
    characters, no path, blank runs folded, and at most ``DESCRIPTION_MAX`` characters, cut at a word with "…".

    ``paths`` are the game's own paths (absolute and relative, which may hold spaces); they and anything else shaped
    like an absolute path are dropped.
    """
    if text is None:
        return None
    text = _CONTROL.sub(" ", unicodedata.normalize("NFC", text).replace("\r\n", "\n").replace("\r", "\n"))
    for path in sorted({unicodedata.normalize("NFC", p) for p in paths if p}, key=len, reverse=True):
        text = text.replace(path, "")
    text = _PATH.sub("", text)
    paragraphs = (" ".join(p.split()) for p in re.split(r"\n\s*\n", text))  # a single line break is a space
    text = "\n\n".join(p for p in paragraphs if p)
    if len(text) > DESCRIPTION_MAX:
        cut = text[: DESCRIPTION_MAX + 1]
        at = max(cut.rfind(" "), cut.rfind("\n"))
        text = cut[: at if at > DESCRIPTION_MAX // 2 else DESCRIPTION_MAX].rstrip() + "…"
    return text or None


def utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class ResolvedNowPlaying:
    title: str
    system_id: str
    game_id: str | None
    started_at: str | None


@dataclass(frozen=True)
class RecentItem:
    device: str
    game_id: str | None
    title: str
    system_id: str
    started_at: str
    play_time: int
    as_of: str | None  # the device's last history ingest, set only while that device is offline


@dataclass(frozen=True)
class PlayedItem:
    """A tile's play over a period. ``game_id`` opens it (its primary member); None for a session nothing matched."""

    game_id: str | None
    last_game_id: str | None  # the version played last
    title: str
    system_id: str
    system_name: str
    seconds: int
    sessions: int
    last_played: str


@dataclass(frozen=True)
class SystemTime:
    id: str
    name: str
    seconds: int
    sessions: int


@dataclass(frozen=True)
class DeviceTime:
    name: str
    label: str
    seconds: int
    sessions: int


@dataclass(frozen=True)
class SessionItem:
    device: str
    game_id: str | None
    title: str
    system_id: str
    started_at: str
    ended_at: str | None  # None while it runs
    seconds: int


@dataclass(frozen=True)
class Stats:
    period: str
    seconds: int
    sessions: int
    games: int  # tiles played
    most_time: list[PlayedItem]
    most_sessions: list[PlayedItem]
    systems: list[SystemTime]
    devices: list[DeviceTime]
    recent: list[SessionItem]


@dataclass(frozen=True)
class LibraryTotals:
    systems: int  # systems with at least one game
    games: int  # tiles
    versions: int  # every file
    favorites: int
    played: int  # tiles with a stored session: the played filter's own definition
    never_played: int


@dataclass(frozen=True)
class LibraryDevice:
    name: str
    label: str
    games: int
    only_here: int  # tiles no other device has
    last_good_sync_at: str | None


@dataclass(frozen=True)
class LibraryCovers:
    uploaded: int
    found: int
    generated: int
    not_looked_up: int


@dataclass(frozen=True)
class Library:
    """The whole library (spec 10): independent of any period, and built only from what is stored."""

    totals: LibraryTotals
    systems: list[LibrarySystemCount]
    devices: list[LibraryDevice]
    covers: LibraryCovers


@dataclass(frozen=True)
class RatedItem:
    game_id: str  # the tile's primary member, which opens its sheet
    title: str
    system_id: str
    system_name: str
    stars: float
    seconds: int
    last_played: str | None


@dataclass(frozen=True)
class RatingSystem:
    id: str
    name: str
    rated: int
    average: float


@dataclass(frozen=True)
class Ratings:
    """The household's ratings (spec 10): independent of any period, built only from what is stored."""

    rated: int  # tiles with a rating
    average: float | None  # in stars; None when nothing is rated
    counts: list[int]  # tiles at 0.5, 1, ... 5 stars: always ten entries
    top: list[RatedItem]
    systems: list[RatingSystem]
    revisit: list[RatedItem]  # rated four stars or more and not played in the last REVISIT_DAYS days


@dataclass(frozen=True)
class PlayDevice:
    name: str
    label: str


@dataclass(frozen=True)
class PlayOnDevice:
    name: str
    label: str
    seconds: int
    last_played_at: str


@dataclass(frozen=True)
class PlayOfVersion:
    label: str  # the version's variant label (its title when it has none), never a path
    seconds: int


@dataclass(frozen=True)
class PlaySession:
    started_at: str
    seconds: int
    device: PlayDevice


@dataclass(frozen=True)
class GamePlay:
    """One tile's play history (spec 10): every version and device summed, from what ingest stored."""

    last_played_at: str | None
    last_device: PlayDevice | None
    first_played_at: str | None
    total_seconds: int
    sessions: int
    by_device: list[PlayOnDevice]  # only when more than one device has sessions
    by_version: list[PlayOfVersion]  # only when more than one version has sessions
    recent: list[PlaySession]
    playing_on: str | None  # the device name while a session of this tile runs
    as_of: str | None  # the oldest history ingest among offline devices that have the tile: the numbers may be behind


@dataclass(frozen=True)
class GameAbout:
    """A sheet's "About" section (spec 10): what sync stored, plus what a device said when the sheet opened."""

    game_id: str
    year: int | None
    players: int | None
    developer: str | None
    genres: list[str]
    boards: list[str]
    description: str | None  # cleaned; the stored one when no device that has the game answers
    images: list[str]  # picture kinds to show (SHOT_KINDS order); empty unless a device that has the game is online
    online: bool  # a device that has the game is online


@dataclass(frozen=True)
class Availability:
    available: bool
    reason: Literal["not_on_device", "core_missing"] | None


@dataclass(frozen=True)
class VariantItem:
    """One offered member of a group: a game id the sheet can launch, star and show availability for."""

    id: str
    label: str
    favorite: bool
    availability: dict[str, Availability]
    cover: str | None = None  # the version of the uploaded cover it shows (its own or another member's), if any
    own_cover: bool = False  # it has an uploaded cover of its own


@dataclass(frozen=True)
class GameItem:
    """A group as one tile: the primary member's id and title, availability and favorite over every member."""

    id: str
    title: str
    system_id: str
    system_name: str
    favorite: bool
    availability: dict[str, Availability]
    variants: list[VariantItem]
    cover: str | None = None  # the uploaded cover the tile (the primary) shows, as VariantItem.cover
    rating: float | None = None  # stars, from 0.5 in halves: the tile's, whichever version it was set from


@dataclass(frozen=True)
class GamePage:
    items: list[GameItem]
    total: int


@dataclass(frozen=True)
class SystemItem:
    id: str
    name: str
    manufacturer: str | None
    game_count: int
    pinned: bool = True  # on the ribbon (every system is when none is configured)


@dataclass(frozen=True)
class LastLaunched:
    game_id: str
    title: str
    at: str


@dataclass(frozen=True)
class SyncState:
    running: bool
    status: str | None
    finished_at: str | None
    last_good_at: str | None
    error: str | None
    seen: int
    added: int
    missing: int


@dataclass(frozen=True)
class SyncResult:
    device: str
    status: Literal["ok", "failed"]
    seen: int
    added: int
    missing: int
    error: str | None


def _union(per_member: list[Availability]) -> Availability:
    """A tile's availability on one device: available when any member is, else the most specific reason."""
    if any(a.available for a in per_member):
        return Availability(True, None)
    if any(a.reason == "core_missing" for a in per_member):
        return Availability(False, "core_missing")
    return Availability(False, "not_on_device")


RIBBON_KEY = "ribbon"  # the settings row that holds the ribbon chosen in the browser
RIBBON_MAX = 200  # system ids in one stored ribbon


def _ribbon_ids(ids: Sequence[str]) -> tuple[str, ...]:
    """Lower-cased, first occurrence kept, order kept."""
    return tuple(dict.fromkeys(i.lower() for i in ids))


class SyncRateLimited(Exception):
    def __init__(self, wait: float) -> None:
        super().__init__(f"A sync was requested too recently; try again in {max(wait, 1):.0f}s.")
        self.wait = wait


class Catalog:
    def __init__(
        self,
        db: Database,
        registry: DeviceRegistry,
        hub: EventHub,
        *,
        now: Callable[[], datetime] = utcnow,
        clock: Callable[[], float] = time.monotonic,
        ribbon: Sequence[str] = (),
    ) -> None:
        self.db = db
        # The ribbon in effect, read by everything that lists or narrows: system ids in ribbon order, lower-cased;
        # empty = every system is pinned. The one place it is written is `_apply_ribbon` (spec 10).
        self._configured_ribbon = _ribbon_ids(ribbon)
        self.ribbon = self._configured_ribbon
        self.ribbon_stored = False  # True while a ribbon chosen in the browser is in effect
        self.registry = registry
        self.hub = hub
        self._now = now
        self._running: dict[str, asyncio.Task[SyncResult]] = {}
        self._asking: dict[str, asyncio.Task[AboutRow | None]] = {}  # game id -> its media.meta read in flight
        self._sync_now = KeyedTokenBucket(SYNC_NOW_BURST, SYNC_NOW_REFILL_PER_SECOND, clock=clock)
        self._apply_ribbon()
        with self.db.transaction():
            self.regroup()

    def _stamp(self) -> str:
        return self._now().isoformat(timespec="microseconds")

    async def sync(self, device: str) -> SyncResult:
        """Sync one device, or join the run already in flight. KeyError for a device with no target."""
        if self.registry.target(device) is None:
            raise KeyError(device)
        task = self._running.get(device)
        if task is None:
            task = asyncio.create_task(self._run(device))
            self._running[device] = task
            task.add_done_callback(lambda _: self._running.pop(device, None))  # one task per device at a time
        # Shielded so a cancelled caller (a closed HTTP request) can't cancel the run others wait on.
        return await asyncio.shield(task)

    async def cancel_runs(self) -> None:
        """Cancel every sync in flight and wait for each to record itself as interrupted (shutdown)."""
        runs = list(self._running.values())
        asks = list(self._asking.values())  # media.meta reads for a sheet: nobody waits for them at shutdown
        for task in (*runs, *asks):
            task.cancel()
        await asyncio.gather(*runs, *asks, return_exceptions=True)

    async def sync_now(self, device: str) -> SyncResult:
        """A user-requested sync: joining a run in flight is free, starting one takes a token."""
        if self.registry.target(device) is None:
            raise KeyError(device)
        if device not in self._running:
            wait = self._sync_now.take(device)
            if wait > 0:
                raise SyncRateLimited(wait)
        return await self.sync(device)

    async def _run(self, device: str) -> SyncResult:
        info = self.registry.info(device)
        target = self.registry.target(device)
        assert info is not None and target is not None
        label = info.label
        run_id: int | None = None
        seen = added = missing = 0
        error: str | None = None
        try:
            started = self._stamp()
            run_id = self.db.start_sync_run(device, started)
            self.hub.publish({"type": "sync.started", "device": device})
            systems = await target.systems()
            entries = [entry async for entry in target.catalog()]
            seen = len(entries)
            with self.db.transaction():
                added = self._apply(device, systems, entries, started)
                missing = self.db.mark_missing(device, started)
                self.regroup()
        except TargetError as exc:
            error = str(exc)
        except Exception:
            log.exception("Sync of %s failed unexpectedly.", device)
            error = f"Sync of {label} failed unexpectedly; see the server log."
        except asyncio.CancelledError:
            if run_id is not None:
                self.db.finish_sync_run(run_id, self._stamp(), "failed", 0, 0, 0, f"Sync of {label} was interrupted.")
            self.hub.publish({"type": "sync.finished", "device": device, "status": "failed"})
            raise
        status: Literal["ok", "failed"] = "ok" if error is None else "failed"
        if error is not None:
            seen = added = missing = 0
        if run_id is not None:
            try:
                self.db.finish_sync_run(run_id, self._stamp(), status, seen, added, missing, error)
            except Exception:
                log.exception("Could not record the result of the sync of %s.", device)
        self.hub.publish(
            {"type": "sync.finished", "device": device, "status": status, "added": added, "missing": missing}
        )
        return SyncResult(device, status, seen, added, missing, error)

    def _apply(self, device: str, systems: list[SystemAvailability], entries: list[CatalogEntry], stamp: str) -> int:
        for s in systems:
            self.db.upsert_system(s.system_id, s.name, s.manufacturer, s.release_date)
            self.db.set_device_system(device, s.system_id, s.available, s.media_count, stamp)
        added = 0
        known = {s.system_id for s in systems}
        for e in entries:
            if e.system_id not in known:  # systems() and catalog() are separate reads; the device may have changed
                self.db.ensure_system(e.system_id)
                known.add(e.system_id)
            gid = game_id(e.system_id, e.rel_path)
            if self.db.upsert_game(gid, e.system_id, e.title, stamp):
                added += 1
            self.db.set_game_meta(gid, e.meta)
            self.db.upsert_device_media(device, gid, e.ref.token, e.abs_path, e.rel_path, stamp, e.has_cover)
        return added

    def regroup(self) -> int:
        """Place every game in its group (spec 6.2) and store what changed; returns how many games changed.

        Runs over the whole catalog, not one device's entries: a group can span devices, and presence on any
        of them decides which members are offered. Call it inside a transaction.
        """
        groups: dict[str, list[GroupingRow]] = {}
        for row in self.db.grouping_rows():
            groups.setdefault(group_key(row.system_id, row.title), []).append(row)
        changed: list[tuple[str, str, int | None, str]] = []
        for key, rows in groups.items():
            placed = arrange([Member(r.id, r.title, r.rel_path, r.present) for r in rows])
            for r in rows:
                p = placed[r.id]
                if (r.group_key, r.variant_label, r.variant_rank, r.is_primary) != (key, p.label, p.rank, p.primary):
                    changed.append((key, p.label, p.rank, r.id))
        self.db.set_grouping(changed)
        return len(changed)

    # -- history and now playing (spec 7.2) --------------------------------------------------

    async def ingest_history(self, device: str) -> None:
        """Store the device's sessions, newest first, until a page is all stored already or the page cap is hit.

        A device that can't answer is skipped, not an error.
        """
        target = self.registry.target(device)
        if target is None:
            raise KeyError(device)

        def caught_up(page: list[HistoryEntry]) -> bool:
            stored = self.db.stored_sessions(device, [e.started_at for e in page])
            return all(stored.get(e.started_at) == (e.ended_at, e.play_time) for e in page)

        try:
            entries = await target.history(HISTORY_LIMIT, pages=HISTORY_PAGES, caught_up=caught_up)
        except TargetError as exc:
            log.info("History of %s not ingested: %s", device, exc)
            return
        rows = {
            e.started_at: HistoryRow(
                device=device,
                started_at=e.started_at,
                # ASSUMPTION Z-HISTORY-PATH: history paths equal the indexed paths
                game_id=self.db.game_id_for_path(device, e.abs_path) if e.abs_path else None,
                system_id=e.system_id,
                media_name=e.media_name,
                play_time=e.play_time,
                ingested_at=None,
                ended_at=e.ended_at,
            )
            for e in reversed(entries)  # a start time seen twice keeps its newest reading
        }
        self.db.upsert_history(device, list(rows.values()), self._stamp())

    def resolve_now_playing(self, device: str) -> ResolvedNowPlaying | None:
        if self.registry.info(device) is None:
            raise KeyError(device)
        playing = self.registry.status(device).now_playing
        if playing is None:
            return None
        gid = self.db.game_id_for_path(device, playing.abs_path) if playing.abs_path else None
        game = self.db.game(gid) if gid else None
        return ResolvedNowPlaying(
            game.title if game else playing.media_name, playing.system_id, game.id if game else None, playing.started_at
        )

    def recent(self, limit: int = 50) -> list[RecentItem]:
        as_of: dict[str, str | None] = {}
        items: list[RecentItem] = []
        for row in self.db.recent_distinct(limit):
            if row.device not in as_of:
                known = self.registry.info(row.device) is not None
                offline = known and not self.registry.status(row.device).online
                as_of[row.device] = self.db.history_as_of(row.device) if offline else None
            game = self.db.game(row.game_id) if row.game_id else None
            items.append(
                RecentItem(
                    row.device,
                    row.game_id,
                    game.title if game else row.media_name,
                    row.system_id,
                    row.started_at,
                    row.play_time,
                    as_of[row.device],
                )
            )
        return items

    # -- play stats (spec 10) ----------------------------------------------------------------------

    def _since(self, period: str) -> str | None:
        days = PERIOD_DAYS[period]  # KeyError for a period nobody offers
        return None if days is None else (self._now() - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S")

    @staticmethod
    def _played(t: PlayedTile) -> PlayedItem:
        return PlayedItem(
            t.game_id, t.last_game_id, t.title, t.system_id, t.system_name, t.seconds, t.sessions, t.last_played
        )

    def stats(self, period: str) -> Stats:
        """Household-wide play over a period, one entry per tile; KeyError for a period that isn't offered."""
        since = self._since(period)
        totals = self.db.play_totals(since)

        def label(name: str) -> str:
            info = self.registry.info(name)
            return info.label if info is not None else name

        return Stats(
            period,
            totals.seconds,
            totals.sessions,
            totals.tiles,
            [self._played(t) for t in self.db.played_tiles(since, "time", STATS_TOP)],
            [self._played(t) for t in self.db.played_tiles(since, "sessions", STATS_TOP)],
            [SystemTime(x.key, x.name, x.seconds, x.sessions) for x in self.db.played_by_system(since)[:STATS_SYSTEMS]],
            [DeviceTime(x.key, label(x.key), x.seconds, x.sessions) for x in self.db.played_by_device(since)],
            [
                SessionItem(r.device, r.game_id, r.title, r.system_id, r.started_at, r.ended_at, r.play_time)
                for r in self.db.recent_sessions(since, STATS_RECENT)
            ],
        )

    # -- library counts (spec 10) --------------------------------------------------------------------

    def library(self) -> Library:
        """How big the library is, where it is and how much of it has been played: no period, no device call."""
        systems = self.db.library_by_system()
        games = sum(s.games for s in systems)
        played = sum(s.played for s in systems)
        counted: dict[str, LibraryDeviceCount] = {d.device: d for d in self.db.library_by_device()}
        devices: list[LibraryDevice] = []
        for name in self.registry.names():
            info = self.registry.info(name)
            have = counted.get(name)
            state = self.sync_state(name)
            devices.append(
                LibraryDevice(
                    name,
                    info.label if info is not None else name,
                    have.games if have else 0,
                    have.only if have else 0,
                    state.last_good_at if state else None,
                )
            )
        covers = self.db.library_covers()
        return Library(
            LibraryTotals(
                len(systems),
                games,
                sum(s.versions for s in systems),
                sum(s.favorites for s in systems),
                played,
                games - played,
            ),
            systems,
            devices,
            LibraryCovers(covers.uploaded, covers.found, covers.generated, covers.not_looked_up),
        )

    # -- ratings (spec 10) ---------------------------------------------------------------------------

    def ratings(self) -> Ratings:
        """What has been rated: how many, the average, the spread, the best, and what to go back to. No period,
        no device call."""
        counts = self.db.rating_counts()
        spread = [counts.get(half, 0) for half in range(1, 11)]
        rated = sum(spread)

        def item(t: RatedTile) -> RatedItem:
            return RatedItem(t.game_id, t.title, t.system_id, t.system_name, t.half_stars / 2, t.seconds, t.last_played)

        cutoff = (self._now() - timedelta(days=REVISIT_DAYS)).strftime("%Y-%m-%dT%H:%M:%S")
        return Ratings(
            rated,
            round(sum(h * n for h, n in zip(range(1, 11), spread, strict=True)) / 2 / rated, 2) if rated else None,
            spread,
            [item(t) for t in self.db.rated_tiles(min_half_stars=1, not_played_since=None, limit=RATINGS_TOP)],
            [
                RatingSystem(x.id, x.name, x.rated, round(x.half_stars / 2 / x.rated, 2))
                for x in self.db.rating_by_system()
            ],
            [
                item(t)
                for t in self.db.rated_tiles(
                    min_half_stars=REVISIT_MIN_HALF_STARS, not_played_since=cutoff, limit=RATINGS_REVISIT
                )
            ],
        )

    def continue_playing(self, limit: int = CONTINUE_LIMIT) -> list[PlayedItem]:
        """The last distinct games played, most recent first: only tiles that can be opened and are on some device."""
        return [self._played(t) for t in self.db.played_tiles(None, "recent", limit, continuing=True)]

    # -- one game's play history (spec 10) ----------------------------------------------------------

    def _play_device(self, name: str) -> PlayDevice:
        info = self.registry.info(name)
        return PlayDevice(name, info.label if info is not None else name)  # a device since removed keeps its name

    def _playing_on(self, group_key: str) -> str | None:
        """The first device whose running game belongs to the tile: the state the device cards show, not the cache."""
        for name in self.registry.names():
            playing = self.resolve_now_playing(name)
            member = self.db.game(playing.game_id) if playing is not None and playing.game_id else None
            if member is not None and member.group_key == group_key:
                return name
        return None

    def _play_as_of(self, group_key: str) -> str | None:
        members = self.db.group_members([group_key])
        on_devices = {
            d for per in self.db.presence([m.id for m in members]).values() for d, p in per.items() if p.present
        }
        offline = [
            d for d in sorted(on_devices) if self.registry.info(d) is not None and not self.registry.status(d).online
        ]
        stamps = [t for d in offline if (t := self.db.history_as_of(d)) is not None]
        return min(stamps) if stamps else None

    def play(self, game_id: str) -> GamePlay | None:
        """The play history of the tile ``game_id`` belongs to, or None for a game that isn't in the catalog.

        Reads only what ingest stored (and the devices' current state): no device call.
        """
        row = self.db.game(game_id)
        if row is None:
            return None
        key = row.group_key
        rows = self.db.group_play(key)
        last = max(rows, key=lambda r: r.last_started, default=None)
        devices: dict[str, list[GroupPlay]] = {}
        versions: dict[str, int] = {}
        for r in rows:
            devices.setdefault(r.device, []).append(r)
            versions[r.game_id] = versions.get(r.game_id, 0) + r.seconds
        by_device = [
            PlayOnDevice(d, self._play_device(d).label, sum(x.seconds for x in rs), max(x.last_started for x in rs))
            for d, rs in devices.items()
        ]
        by_device.sort(key=lambda x: (-x.seconds, x.name))

        def version_label(gid: str) -> str:
            member = self.db.game(gid)
            return (member.variant_label or member.title) if member is not None else gid

        by_version = [PlayOfVersion(version_label(g), s) for g, s in versions.items()]
        by_version.sort(key=lambda x: (-x.seconds, x.label))
        recent = self.db.sessions_of_group(key, PLAY_RECENT)
        return GamePlay(
            last_played_at=last.last_started if last else None,
            last_device=self._play_device(recent[0].device) if recent else None,
            first_played_at=min((r.first_started for r in rows), default=None),
            total_seconds=sum(r.seconds for r in rows),
            sessions=sum(r.sessions for r in rows),
            by_device=by_device if len(devices) > 1 else [],
            by_version=by_version if len(versions) > 1 else [],
            recent=[PlaySession(s.started_at, s.play_time, self._play_device(s.device)) for s in recent],
            playing_on=self._playing_on(key),
            as_of=self._play_as_of(key),
        )

    # -- catalog queries (spec 10) -----------------------------------------------------------

    def _target_devices(self) -> list[str]:
        return [n for n in self.registry.names() if self.registry.target(n) is not None]

    def _game_items(self, rows: list[GameRow]) -> list[GameItem]:
        """Tiles for primary rows: each with its group's offered members, in the sheet's order."""
        members: dict[str, list[GameRow]] = {}
        for m in self.db.group_members([r.group_key for r in rows]):
            members.setdefault(m.group_key, []).append(m)
        ids = [r.id for r in rows] + [m.id for ms in members.values() for m in ms]
        presence = self.db.presence(ids)
        favorites = self.db.favorite_ids(ids)
        ratings = self.db.group_ratings([r.group_key for r in rows])
        devices = self._target_devices()
        uploads: dict[str, list[ArtRow]] = {}  # group key -> its uploaded covers, the primary's first (spec 8.4)
        for key, upload in self.db.group_uploads([r.group_key for r in rows]):
            uploads.setdefault(key, []).append(upload)

        def cover(m: GameRow) -> tuple[str | None, bool]:
            group = uploads.get(m.group_key, [])
            own = next((u for u in group if u.game_id == m.id), None)
            shown = own or (group[0] if group else None)
            return (shown.version if shown else None), own is not None

        def availability(game_id: str) -> dict[str, Availability]:
            out: dict[str, Availability] = {}
            for d in devices:
                p = presence.get(game_id, {}).get(d)
                if p is None or not p.present:
                    out[d] = Availability(False, "not_on_device")
                elif not p.system_available:
                    out[d] = Availability(False, "core_missing")
                else:
                    out[d] = Availability(True, None)
            return out

        items: list[GameItem] = []
        for r in rows:
            group = members.get(r.group_key) or [r]  # a primary is always offered; the fallback is belt and braces
            variants = [
                VariantItem(m.id, m.variant_label, m.id in favorites, availability(m.id), *cover(m)) for m in group
            ]
            items.append(
                GameItem(
                    r.id,
                    r.title,
                    r.system_id,
                    r.system_name,
                    any(v.favorite for v in variants),
                    {d: _union([v.availability[d] for v in variants]) for d in devices},
                    variants,
                    cover(r)[0],
                    None if r.group_key not in ratings else ratings[r.group_key] / 2,
                )
            )
        return items

    def _check_device(self, device: str | None) -> None:
        if device is not None and self.registry.info(device) is None:  # misconfigured devices are known, just empty
            raise KeyError(device)

    def games(self, f: GameFilter, *, device: str | None, offset: int, limit: int) -> GamePage:
        """The list's tiles; ``device`` only has to be configured, the filter says what it narrows."""
        self._check_device(device)
        rows, total = self.db.query_games(replace(f, ribbon=self.ribbon), offset=offset, limit=limit)
        return GamePage(self._game_items(rows), total)

    def pick(self, f: GameFilter, *, device: str | None, rng: random.Random | None = None) -> GameItem | None:
        """One tile chosen uniformly from what ``games`` would list, or None when nothing matches."""
        self._check_device(device)
        row = self.db.pick_game(replace(f, launchable=True, ribbon=self.ribbon), rng or random.Random())
        return None if row is None else self._game_items([row])[0]

    def game(self, game_id: str) -> GameItem | None:
        """The tile of the group ``game_id`` belongs to; any member's id finds it."""
        row = self.db.game(game_id)
        if row is None:
            return None
        return self._game_items([self.db.primary_of(row.group_key) or row])[0]

    def facets(self, f: GameFilter, *, device: str | None) -> Facets:
        """The metadata values the list could narrow to, with tile counts (spec 10); no device call."""
        self._check_device(device)
        return self.db.facets(replace(f, ribbon=self.ribbon))

    # -- a game's "About" (spec 10) ------------------------------------------------------------------

    def _online_holders(self, game_id: str) -> list[tuple[str, LaunchTarget, TargetRef]]:
        """Each online device that has the game now, with the ref to ask it by."""
        out: list[tuple[str, LaunchTarget, TargetRef]] = []
        for name in self.registry.names():
            target = self.registry.target(name)
            media = self.db.device_media(name, game_id)
            if target is None or media is None or not media.present or not self.registry.status(name).online:
                continue
            out.append((name, target, TargetRef(media.media_ref, media.rel_path)))
        return out

    async def about(self, game_id: str) -> GameAbout | None:
        """What the sheet's About section shows for one game id (a version), or None for a game not in the catalog.

        The stored metadata needs no device. The description and picture kinds come from ``media.meta`` on an online
        device that has the game, at most once per ``ABOUT_FRESH_DAYS``, and are kept for when none is on. Pictures
        are offered only while such a device is online (spec 10).
        """
        stored = self.db.game_meta(game_id)
        if stored is None:
            return None
        holders = self._online_holders(game_id)
        row = self.db.about(game_id)
        stale = (self._now() - timedelta(days=ABOUT_FRESH_DAYS)).isoformat(timespec="microseconds")
        if holders and (row is None or row.fetched_at < stale):
            task = self._asking.get(game_id)
            if task is None:
                task = asyncio.create_task(self._ask_about(game_id, holders))
                self._asking[game_id] = task
                task.add_done_callback(lambda _: self._asking.pop(game_id, None))
            row = await asyncio.shield(task) or row
        images = [k for k in SHOT_KINDS if row is not None and k in row.image_types] if holders else []
        return GameAbout(
            game_id,
            stored.year,
            stored.players,
            stored.developer,
            stored.genres,
            stored.boards,
            row.description if row is not None else None,
            images,
            bool(holders),
        )

    async def _ask_about(self, game_id: str, holders: list[tuple[str, LaunchTarget, TargetRef]]) -> AboutRow | None:
        for name, target, ref in holders:
            try:
                said = await target.about(ref)
            except TargetError as exc:
                log.info("No description of %s from %s: %s", game_id, name, exc)
                continue
            if said is None:  # the ref is stale (a reindex since the last sync): another device may know it
                continue
            kinds = [k for k in SHOT_KINDS if k in said.image_types]
            rows = [m for n in self.registry.names() if (m := self.db.device_media(n, game_id)) is not None]
            paths = [p for m in rows for p in (m.abs_path, m.rel_path, PurePosixPath(m.abs_path).name)]
            self.db.set_about(game_id, clean_description(said.description, paths), kinds, self._stamp())
            return self.db.about(game_id)
        return None

    def systems(self) -> list[SystemItem]:
        """Every system with games: the ribbon's first, in its order, then the rest as the database lists them."""
        rows = self.db.systems_with_games()
        if not self.ribbon:
            return [SystemItem(s.id, s.name, s.manufacturer, s.game_count) for s in rows]
        place = {sid: i for i, sid in enumerate(self.ribbon)}
        items = [SystemItem(s.id, s.name, s.manufacturer, s.game_count, s.id.lower() in place) for s in rows]
        return sorted(items, key=lambda s: place.get(s.id.lower(), len(place)))  # stable: the rest keep their order

    # -- the ribbon chosen in the browser (spec 6.3, 10) ----------------------------------------------

    def _apply_ribbon(self) -> None:
        """Put the stored ribbon in effect, else the configured one. A stored value that is not a list of text
        (a hand-edited database) counts as none stored."""
        stored = self.db.get_setting(RIBBON_KEY)
        if isinstance(stored, list) and all(isinstance(i, str) for i in stored):
            self.ribbon, self.ribbon_stored = _ribbon_ids(stored), True
        else:
            self.ribbon, self.ribbon_stored = self._configured_ribbon, False

    def system_ids(self) -> dict[str, str]:
        """Every system with games, as {lower-case id: the id as the catalog spells it}."""
        return {s.id.lower(): s.id for s in self.db.systems_with_games()}

    def set_ribbon(self, ids: Sequence[str]) -> None:
        """Store the ribbon (an empty list means every system) and use it from the next read on.

        The caller has checked ``ids`` against ``system_ids``; they are stored as given.
        """
        self.db.set_setting(RIBBON_KEY, list(ids), self._stamp())
        self._apply_ribbon()

    def reset_ribbon(self) -> bool:
        """Delete the stored ribbon so the configured one applies again; False when none was stored."""
        removed = self.db.delete_setting(RIBBON_KEY)
        self._apply_ribbon()
        return removed

    def announce_ribbon(self) -> None:
        """Tell every open browser to read the ribbon again. The event carries nothing but its type."""
        self.hub.publish({"type": "ribbon"})

    def set_favorite(self, game_id: str, on: bool) -> bool:
        if self.db.game(game_id) is None:
            return False
        self.db.set_favorite(game_id, on, self._stamp())
        return True

    def set_rating(self, game_id: str, stars: float) -> bool:
        """Rate the tile ``game_id`` belongs to, from that version (``stars`` is 0.5 to 5 in halves, checked by the
        caller); False for a game that isn't in the catalog."""
        if self.db.game(game_id) is None:
            return False
        self.db.set_rating(game_id, round(stars * 2), self._stamp())
        return True

    def clear_rating(self, game_id: str) -> bool:
        """Remove the rating of the tile ``game_id`` belongs to; False when it has none (or no such game)."""
        return self.db.clear_rating(game_id)

    def last_launched(self, device: str) -> LastLaunched | None:
        launch = self.db.last_ok_launch(device)
        if launch is None:
            return None
        game = self.db.game(launch.game_id)
        return LastLaunched(launch.game_id, game.title if game else launch.game_id, launch.requested_at)

    def sync_running(self, device: str) -> bool:
        return device in self._running

    def sync_state(self, device: str) -> SyncState | None:
        last = self.db.last_sync(device)
        if last is None:
            return None
        good = self.db.last_good_sync(device)
        return SyncState(
            self.sync_running(device),
            last.status,
            last.finished_at,
            good.finished_at if good else None,
            last.error,
            last.seen,
            last.added,
            last.missing,
        )
