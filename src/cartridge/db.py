"""SQLite catalog (spec 6.3): one connection, synchronous, called from the event loop.

Games are never deleted: a game missing from a device's latest sync gets present = 0 there,
and is hidden from listings only when it is present on no device. Timestamps are ISO-8601 UTC
strings supplied by callers, so tests need no clock.
"""

from __future__ import annotations

import hashlib
import json
import random
import sqlite3
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

from .ids import sort_title
from .targets.base import GameMeta

QUICK_CHECK_SECONDS = 60.0  # how long a passing integrity check stands for readiness
TagKind = Literal["genre", "board"]
DECADE = 10

_MIGRATIONS = [
    # version 1
    """
    CREATE TABLE systems (id TEXT PRIMARY KEY, name TEXT NOT NULL, manufacturer TEXT, release_date TEXT);
    CREATE TABLE games (
        seq INTEGER PRIMARY KEY,
        id TEXT UNIQUE NOT NULL,
        system_id TEXT NOT NULL REFERENCES systems(id),
        title TEXT NOT NULL,
        sort_title TEXT NOT NULL,
        first_seen TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    CREATE INDEX games_sort ON games(sort_title, id);
    CREATE VIRTUAL TABLE games_fts USING fts5(
        title, content='games', content_rowid='seq', tokenize="unicode61 remove_diacritics 2"
    );
    CREATE TRIGGER games_ai AFTER INSERT ON games BEGIN
        INSERT INTO games_fts(rowid, title) VALUES (new.seq, new.title);
    END;
    CREATE TRIGGER games_ad AFTER DELETE ON games BEGIN
        INSERT INTO games_fts(games_fts, rowid, title) VALUES ('delete', old.seq, old.title);
    END;
    CREATE TRIGGER games_au AFTER UPDATE OF title ON games BEGIN
        INSERT INTO games_fts(games_fts, rowid, title) VALUES ('delete', old.seq, old.title);
        INSERT INTO games_fts(rowid, title) VALUES (new.seq, new.title);
    END;
    CREATE TABLE device_systems (
        device TEXT NOT NULL,
        system_id TEXT NOT NULL REFERENCES systems(id),
        available INTEGER NOT NULL,
        media_count INTEGER NOT NULL,
        synced_at TEXT NOT NULL,
        PRIMARY KEY (device, system_id)
    );
    CREATE TABLE device_media (
        device TEXT NOT NULL,
        game_id TEXT NOT NULL REFERENCES games(id),
        media_ref TEXT NOT NULL,
        abs_path TEXT NOT NULL,
        rel_path TEXT NOT NULL,
        present INTEGER NOT NULL,
        synced_at TEXT NOT NULL,
        PRIMARY KEY (device, game_id)
    );
    CREATE INDEX device_media_path ON device_media(device, abs_path);
    CREATE TABLE favorites (game_id TEXT PRIMARY KEY REFERENCES games(id), added_at TEXT NOT NULL);
    CREATE TABLE history (
        device TEXT NOT NULL,
        started_at TEXT NOT NULL,
        game_id TEXT,
        system_id TEXT NOT NULL,
        media_name TEXT NOT NULL,
        play_time INTEGER NOT NULL,
        ingested_at TEXT,
        PRIMARY KEY (device, started_at)
    );
    CREATE INDEX history_recent ON history(started_at DESC);
    CREATE TABLE launches (
        id INTEGER PRIMARY KEY,
        device TEXT NOT NULL,
        game_id TEXT NOT NULL,
        requested_at TEXT NOT NULL,
        outcome TEXT NOT NULL,
        detail TEXT
    );
    CREATE INDEX launches_device ON launches(device, outcome, requested_at);
    CREATE TABLE art (
        game_id TEXT PRIMARY KEY,
        source TEXT NOT NULL,
        file TEXT,
        content_type TEXT,
        status TEXT NOT NULL,
        fetched_at TEXT NOT NULL,
        retry_after TEXT
    );
    CREATE TABLE sync_runs (
        id INTEGER PRIMARY KEY,
        device TEXT NOT NULL,
        started_at TEXT NOT NULL,
        finished_at TEXT,
        status TEXT NOT NULL,
        seen INTEGER NOT NULL DEFAULT 0,
        added INTEGER NOT NULL DEFAULT 0,
        missing INTEGER NOT NULL DEFAULT 0,
        error TEXT
    );
    """,
    # version 2: versions of a game (spec 6.2). Until the next regroup every game is a group of its own.
    """
    ALTER TABLE games ADD COLUMN group_key TEXT NOT NULL DEFAULT '';
    ALTER TABLE games ADD COLUMN variant_label TEXT NOT NULL DEFAULT '';
    ALTER TABLE games ADD COLUMN variant_rank INTEGER;
    ALTER TABLE games ADD COLUMN is_primary INTEGER NOT NULL DEFAULT 1;
    UPDATE games SET group_key = id, variant_rank = 0;
    CREATE INDEX games_group ON games(group_key, is_primary);
    """,
    # version 3: whether the device said it has a cover (spec 8.1); NULL is unknown, as for a row without the field.
    """
    ALTER TABLE device_media ADD COLUMN has_cover INTEGER;
    """,
    # version 4: every session, not just the newest per game (spec 6.3). `ended_at` is NULL while a session runs
    # (and for a row cached before this migration, until its next ingest).
    """
    ALTER TABLE history ADD COLUMN ended_at TEXT;
    CREATE INDEX history_game ON history(game_id);
    """,
    # version 5: what a row's tags say (spec 6.3, 7.1), and what a device said when a sheet opened (spec 10).
    """
    ALTER TABLE games ADD COLUMN year INTEGER;
    ALTER TABLE games ADD COLUMN players INTEGER;
    ALTER TABLE games ADD COLUMN developer TEXT;
    CREATE TABLE game_tags (
        game_id TEXT NOT NULL REFERENCES games(id),
        kind TEXT NOT NULL,
        value TEXT NOT NULL,
        label TEXT NOT NULL,
        PRIMARY KEY (game_id, kind, value)
    );
    CREATE INDEX game_tags_value ON game_tags(kind, value);
    CREATE TABLE game_about (
        game_id TEXT PRIMARY KEY REFERENCES games(id),
        description TEXT,
        image_types TEXT NOT NULL,
        fetched_at TEXT NOT NULL
    );
    """,
    # version 6: what a person chose in the browser (spec 6.3, 10): one row per setting, its value as JSON.
    """
    CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, changed_at TEXT NOT NULL);
    """,
    # version 7: what the household thinks of a game (spec 6.3, 10): half stars, one row per rated version, and at most
    # one per tile (setting one clears the tile's others; a regroup keeps the newest).
    """
    CREATE TABLE ratings (
        game_id TEXT PRIMARY KEY REFERENCES games(id),
        half_stars INTEGER NOT NULL CHECK (half_stars BETWEEN 1 AND 10),
        rated_at TEXT NOT NULL
    );
    """,
]


def _present_anywhere(alias: str) -> str:
    # IN, not a correlated EXISTS: device_media's key starts with device, so EXISTS would scan it once per game.
    return f"{alias}.id IN (SELECT dm.game_id FROM device_media dm WHERE dm.present = 1)"


def _primary_where(cond: str) -> str:
    """A condition on member ``m``: its group's primary member passes ``cond`` (on ``p``). Metadata filters match a
    group by its primary (spec 10), not by any member, so a tile and its facet counts agree."""
    return f"m.group_key IN (SELECT p.group_key FROM games p WHERE p.is_primary = 1 AND {cond})"


def _tagged(kind: TagKind) -> str:
    return f"p.id IN (SELECT t.game_id FROM game_tags t WHERE t.kind = '{kind}' AND t.value = ?)"


def played_group(alias: str) -> str:
    """A condition for a query over games ``alias``: its group has a session. For filters ("played = yes")."""
    return f"{alias}.group_key IN (SELECT pg.group_key FROM history ph JOIN games pg ON pg.id = ph.game_id)"


@dataclass(frozen=True)
class GameRow:
    id: str
    system_id: str
    system_name: str
    title: str
    sort_title: str
    first_seen: str
    updated_at: str
    group_key: str  # the group of a game (variants.group_key); its own id until the first regroup
    variant_label: str  # what tells it apart from the other members of its group
    variant_rank: int | None  # its place among the members the sheet offers, 0 = primary; None when not offered
    is_primary: bool  # the group's tile


@dataclass(frozen=True)
class GameFilter:
    """What the game list narrows to; the list and the random pick take the same one (spec 7)."""

    system: str | None = None
    q: str | None = None
    present_on: str | None = None  # only games present on this device
    favorites: bool = False
    played: bool | None = None  # True: only played tiles (a session on any device); False: only the never played
    include_unavailable: bool = False
    launchable: bool = False  # with present_on: also only systems whose core the device has (the pick sets it)
    pinned: bool = False  # only the ribbon's systems (the catalog fills ``ribbon``; no ribbon means every system)
    ribbon: tuple[str, ...] = ()  # lower-case system ids of the ribbon; set by the catalog, never by a request
    # Metadata (spec 10), matched on the group's primary member:
    genre: str | None = None  # a top-level genre value
    players: int | None = None  # for at least this many players
    decade: int | None = None  # a year from this one to nine after it (1990: the 1990s)
    board: str | None = None  # an arcade board value


@dataclass(frozen=True)
class FacetValue:
    value: str  # what the filter takes
    label: str
    count: int  # tiles


@dataclass(frozen=True)
class Facets:
    """The metadata a list could narrow by, each value with its tile count under every other filter (spec 10)."""

    genres: list[FacetValue]
    players: list[FacetValue]  # "at least N": a count includes every tile for more
    decades: list[FacetValue]
    boards: list[FacetValue]


@dataclass(frozen=True)
class StoredMeta:
    """One game's stored metadata: what sync kept from its tags."""

    year: int | None
    players: int | None
    developer: str | None
    genres: list[str]  # labels
    boards: list[str]  # labels


@dataclass(frozen=True)
class AboutRow:
    """What a device said about a game when its sheet last opened (spec 10)."""

    game_id: str
    description: str | None
    image_types: tuple[str, ...]
    fetched_at: str


@dataclass(frozen=True)
class GroupingRow:
    """What a regroup reads for one game. Server-only: ``rel_path`` never leaves the catalog."""

    id: str
    system_id: str
    title: str
    rel_path: str
    present: bool
    group_key: str
    variant_label: str
    variant_rank: int | None
    is_primary: bool


@dataclass(frozen=True)
class SyncRun:
    id: int
    device: str
    started_at: str
    finished_at: str | None
    status: str  # running | ok | failed
    seen: int
    added: int
    missing: int
    error: str | None


@dataclass(frozen=True)
class DeviceMedia:
    device: str
    game_id: str
    media_ref: str
    abs_path: str
    rel_path: str  # server-only: what the target needs to rebuild its ref
    present: bool
    synced_at: str
    has_cover: bool | None = None  # what the device's catalog row said; None when it didn't say


@dataclass(frozen=True)
class PresenceRow:
    present: bool
    system_available: bool


@dataclass(frozen=True)
class SystemRow:
    id: str
    name: str
    manufacturer: str | None
    release_date: str | None
    game_count: int


@dataclass(frozen=True)
class LaunchRow:
    id: int
    device: str
    game_id: str
    requested_at: str
    outcome: str
    detail: str | None


@dataclass(frozen=True)
class ArtRow:
    game_id: str
    source: str
    file: str | None
    content_type: str | None
    status: str  # found | none
    fetched_at: str
    retry_after: str | None

    @property
    def version(self) -> str:
        """A short token that changes with every stored cover: an uploaded cover's ``art_url`` ``v`` (spec 8.4)."""
        return hashlib.sha256(f"{self.file}|{self.fetched_at}".encode()).hexdigest()[:8]


@dataclass(frozen=True)
class HistoryRow:
    device: str
    started_at: str
    game_id: str | None
    system_id: str
    media_name: str
    play_time: int
    ingested_at: str | None
    ended_at: str | None = None  # None while the session runs


@dataclass(frozen=True)
class SessionRow:
    """One play session (spec 6.3). ``game_id`` is the member played, None when no catalog game matched."""

    device: str
    started_at: str
    ended_at: str | None
    play_time: int
    game_id: str | None
    title: str  # the catalog title, else the name Zaparoo recorded
    system_id: str
    system_name: str


@dataclass(frozen=True)
class PlayedTile:
    """What one tile (a group, or an unmatched name on one system) was played for over a period."""

    tile: str  # the group key; ``x:<system>|<name>`` for sessions no catalog game matched
    game_id: str | None  # the tile's primary member; None when unmatched
    last_game_id: str | None  # the member played last
    title: str
    system_id: str
    system_name: str
    seconds: int
    sessions: int
    last_played: str


@dataclass(frozen=True)
class PlayedSlice:
    """Time and sessions on one system or one device over a period."""

    key: str  # a system id or a device name
    name: str  # a system's name; a device's name again (the label is the registry's)
    seconds: int
    sessions: int


@dataclass(frozen=True)
class PlayTotals:
    seconds: int
    sessions: int
    tiles: int


@dataclass(frozen=True)
class GroupPlay:
    """One version of a tile's sessions on one device, summed: what the launch sheet's play history is built from."""

    device: str
    game_id: str  # the version played
    seconds: int
    sessions: int
    first_started: str
    last_started: str


PlayOrder = Literal["time", "sessions", "recent"]


@dataclass(frozen=True)
class LibrarySystemCount:
    """What one system holds (spec 10): tiles, files, and how many tiles are played and favorites."""

    id: str
    name: str
    games: int  # tiles
    versions: int  # every offered file of those tiles that some device has
    played: int
    favorites: int


@dataclass(frozen=True)
class LibraryDeviceCount:
    """Tiles a device has, and the tiles that no other device has."""

    device: str
    games: int
    only: int


@dataclass(frozen=True)
class CoverCounts:
    """Tiles by the cover they show: an upload, a found one, a generated tile, or nothing looked up yet."""

    uploaded: int
    found: int
    generated: int
    not_looked_up: int


@dataclass(frozen=True)
class RatedTile:
    """One rated tile (spec 10): its primary member, the rating in half stars and what it was played for."""

    game_id: str  # the tile's primary member
    title: str
    system_id: str
    system_name: str
    half_stars: int
    seconds: int  # time played over every version, all time
    last_played: str | None  # newest session start over every version; None when never played


@dataclass(frozen=True)
class RatedSystem:
    """The tiles of one system that are rated."""

    id: str
    name: str
    rated: int
    half_stars: int  # the sum of the ratings, so the caller can average without rounding twice


def fts_query(q: str) -> str | None:
    """Turn user text into a prefix-AND FTS5 query; every token is quoted so syntax can't leak."""
    tokens = [t for t in q.split() if t]
    if not tokens:
        return None
    return " ".join('"' + t.replace('"', '""') + '"*' for t in tokens)


def _marks(n: int) -> str:
    return ",".join("?" * n)


class Database:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self._clock: Callable[[], float] = time.monotonic
        self._checked_at: float | None = None  # when quick_check last passed
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        self._migrate()

    @classmethod
    def open(cls, path: Path) -> Database:
        path.parent.mkdir(parents=True, exist_ok=True)
        # isolation_level=None: autocommit, so transaction() owns BEGIN/COMMIT explicitly.
        conn = sqlite3.connect(path, isolation_level=None)
        conn.execute("PRAGMA journal_mode = WAL")
        return cls(conn)

    @classmethod
    def memory(cls) -> Database:
        return cls(sqlite3.connect(":memory:", isolation_level=None))

    def close(self) -> None:
        self._conn.close()

    def ping(self) -> bool:
        """Readiness: ``PRAGMA quick_check`` passes, so a corrupt database reports not ready.

        The check reads the whole file, and /healthz is polled (the remote one before auth), so a passing
        verdict is reused for ``QUICK_CHECK_SECONDS``; in between, ``SELECT 1`` still catches a dead handle.
        """
        try:
            now = self._clock()
            if self._checked_at is not None and now - self._checked_at < QUICK_CHECK_SECONDS:
                self._conn.execute("SELECT 1").fetchone()
                return True
            verdict = self._conn.execute("PRAGMA quick_check").fetchone()
        except sqlite3.Error:
            return False
        ok = verdict is not None and verdict[0] == "ok"
        self._checked_at = now if ok else None
        return ok

    def _migrate(self) -> None:
        version = int(self._conn.execute("PRAGMA user_version").fetchone()[0])
        for n, script in enumerate(_MIGRATIONS, start=1):
            if n <= version:
                continue
            try:
                self._conn.executescript(f"BEGIN;\n{script}\nPRAGMA user_version = {n};\nCOMMIT;")
            except sqlite3.Error:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    @contextmanager
    def transaction(self) -> Iterator[None]:
        if self._conn.in_transaction:  # joined: the outermost block commits or rolls back
            yield
            return
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        self._conn.execute("COMMIT")

    # -- catalog -----------------------------------------------------------------------------

    def upsert_system(self, id: str, name: str, manufacturer: str | None, release_date: str | None) -> None:
        self._conn.execute(
            "INSERT INTO systems(id, name, manufacturer, release_date) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET name = excluded.name, manufacturer = excluded.manufacturer, "
            "release_date = excluded.release_date",
            (id, name, manufacturer, release_date),
        )

    def ensure_system(self, id: str) -> None:
        """A placeholder for a system a catalog mentions but systems() didn't list; never overwrites a real row."""
        self._conn.execute("INSERT OR IGNORE INTO systems(id, name) VALUES (?, ?)", (id, id))

    def set_device_system(self, device: str, system_id: str, available: bool, media_count: int, synced_at: str) -> None:
        self._conn.execute(
            "INSERT INTO device_systems(device, system_id, available, media_count, synced_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(device, system_id) DO UPDATE SET available = excluded.available, "
            "media_count = excluded.media_count, synced_at = excluded.synced_at",
            (device, system_id, int(available), media_count, synced_at),
        )

    def upsert_game(self, game_id: str, system_id: str, title: str, now: str) -> bool:
        """Insert or refresh a game; True when it is new. `first_seen` never changes."""
        new = self._conn.execute("SELECT 1 FROM games WHERE id = ?", (game_id,)).fetchone() is None
        self._conn.execute(
            # A new game is a group of its own until the sync's regroup places it.
            "INSERT INTO games(id, system_id, title, sort_title, first_seen, updated_at, group_key, variant_rank) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 0) "
            "ON CONFLICT(id) DO UPDATE SET title = excluded.title, sort_title = excluded.sort_title, "
            "updated_at = excluded.updated_at",
            (game_id, system_id, title, sort_title(title), now, now, game_id),
        )
        return new

    def upsert_device_media(
        self,
        device: str,
        game_id: str,
        media_ref: str,
        abs_path: str,
        rel_path: str,
        synced_at: str,
        has_cover: bool | None = None,
    ) -> None:
        self._conn.execute(
            "INSERT INTO device_media(device, game_id, media_ref, abs_path, rel_path, present, synced_at, has_cover) "
            "VALUES (?, ?, ?, ?, ?, 1, ?, ?) ON CONFLICT(device, game_id) DO UPDATE SET "
            "media_ref = excluded.media_ref, abs_path = excluded.abs_path, rel_path = excluded.rel_path, "
            "present = 1, synced_at = excluded.synced_at, has_cover = excluded.has_cover",
            (device, game_id, media_ref, abs_path, rel_path, synced_at, None if has_cover is None else int(has_cover)),
        )

    def mark_missing(self, device: str, run_stamp: str) -> int:
        """Flip present rows not stamped with this run's `run_stamp` to 0; returns how many flipped.

        Equality, not ordering: every row a run touches carries exactly its stamp, so a clock that
        stepped backwards between runs can't leave unseen rows marked present.
        """
        cur = self._conn.execute(
            "UPDATE device_media SET present = 0 WHERE device = ? AND present = 1 AND synced_at <> ?",
            (device, run_stamp),
        )
        return cur.rowcount

    def grouping_rows(self) -> list[GroupingRow]:
        """Every game with what a regroup needs; ``rel_path`` is the same on every device (it is in the id)."""
        rows = self._conn.execute(
            "SELECT g.id, g.system_id, g.title, g.group_key, g.variant_label, g.variant_rank, g.is_primary, "
            "COALESCE(MIN(dm.rel_path), '') AS rel_path, COALESCE(MAX(dm.present), 0) AS present "
            "FROM games g LEFT JOIN device_media dm ON dm.game_id = g.id GROUP BY g.id"
        ).fetchall()
        return [
            GroupingRow(**{**dict(r), "present": bool(r["present"]), "is_primary": bool(r["is_primary"])}) for r in rows
        ]

    def set_grouping(self, rows: Sequence[tuple[str, str, int | None, str]]) -> None:
        """Store (group_key, variant_label, variant_rank, game id) for each game whose placement changed."""
        self._conn.executemany(
            "UPDATE games SET group_key = ?, variant_label = ?, variant_rank = ?, is_primary = (? IS 0) WHERE id = ?",
            [(key, label, rank, rank, gid) for key, label, rank, gid in rows],
        )
        self._settle_ratings()

    # -- sync runs ---------------------------------------------------------------------------

    def start_sync_run(self, device: str, started_at: str) -> int:
        cur = self._conn.execute(
            "INSERT INTO sync_runs(device, started_at, status) VALUES (?, ?, 'running')", (device, started_at)
        )
        assert cur.lastrowid is not None
        return cur.lastrowid

    def finish_sync_run(
        self,
        run_id: int,
        finished_at: str,
        status: Literal["ok", "failed"],
        seen: int,
        added: int,
        missing: int,
        error: str | None,
    ) -> None:
        self._conn.execute(
            "UPDATE sync_runs SET finished_at = ?, status = ?, seen = ?, added = ?, missing = ?, error = ? "
            "WHERE id = ?",
            (finished_at, status, seen, added, missing, error, run_id),
        )

    def last_sync(self, device: str) -> SyncRun | None:
        return self._sync_run("WHERE device = ?", (device,))

    def last_good_sync(self, device: str) -> SyncRun | None:
        return self._sync_run("WHERE device = ? AND status = 'ok'", (device,))

    def _sync_run(self, where: str, params: tuple[str, ...]) -> SyncRun | None:
        r = self._conn.execute(f"SELECT * FROM sync_runs {where} ORDER BY id DESC LIMIT 1", params).fetchone()
        return None if r is None else SyncRun(**dict(r))

    # -- lookups -----------------------------------------------------------------------------

    def device_media(self, device: str, game_id: str) -> DeviceMedia | None:
        r = self._conn.execute(
            "SELECT * FROM device_media WHERE device = ? AND game_id = ?", (device, game_id)
        ).fetchone()
        if r is None:
            return None
        has_cover = None if r["has_cover"] is None else bool(r["has_cover"])
        return DeviceMedia(**{**dict(r), "present": bool(r["present"]), "has_cover": has_cover})

    def game_id_for_path(self, device: str, abs_path: str) -> str | None:
        r = self._conn.execute(
            "SELECT game_id FROM device_media WHERE device = ? AND abs_path = ? ORDER BY present DESC LIMIT 1",
            (device, abs_path),
        ).fetchone()
        return None if r is None else str(r["game_id"])

    _GAME_SELECT = (
        "SELECT g.id, g.system_id, s.name AS system_name, g.title, g.sort_title, g.first_seen, g.updated_at, "
        "g.group_key, g.variant_label, g.variant_rank, g.is_primary "
        "FROM games g JOIN systems s ON s.id = g.system_id"
    )

    @staticmethod
    def _game_row(r: sqlite3.Row) -> GameRow:
        return GameRow(**{**dict(r), "is_primary": bool(r["is_primary"])})

    def game(self, game_id: str) -> GameRow | None:
        r = self._conn.execute(f"{self._GAME_SELECT} WHERE g.id = ?", (game_id,)).fetchone()
        return None if r is None else self._game_row(r)

    def primary_of(self, group_key: str) -> GameRow | None:
        """A tile's primary member: the one game of the group the grid shows."""
        r = self._conn.execute(
            f"{self._GAME_SELECT} WHERE g.group_key = ? AND g.is_primary = 1 ORDER BY g.id LIMIT 1", (group_key,)
        ).fetchone()
        return None if r is None else self._game_row(r)

    def group_members(self, group_keys: Sequence[str]) -> list[GameRow]:
        """The offered members of each group, in the sheet's order (primary first)."""
        if not group_keys:
            return []
        rows = self._conn.execute(
            f"{self._GAME_SELECT} WHERE g.group_key IN ({_marks(len(group_keys))}) AND g.variant_rank IS NOT NULL "
            "ORDER BY g.group_key, g.variant_rank, g.id",
            list(group_keys),
        ).fetchall()
        return [self._game_row(r) for r in rows]

    @staticmethod
    def _tiles_where(f: GameFilter) -> tuple[str, list[object]]:
        """The WHERE clause for the primary rows of the groups an offered member of which passes every filter.

        The one place a list filter lives: each filter is one (condition on the member ``m``, parameters) entry, and
        a new filter is one more line. The list (``query_games``) and the pick (``pick_game``) both build on it.
        """
        match = fts_query(f.q) if f.q is not None else None
        filters: list[tuple[str, tuple[object, ...]] | None] = [
            ("m.variant_rank IS NOT NULL", ()),  # offered members only
            ("m.system_id = ?", (f.system,)) if f.system is not None else None,
            ("m.seq IN (SELECT rowid FROM games_fts WHERE games_fts MATCH ?)", (match,)) if match is not None else None,
            (
                "EXISTS (SELECT 1 FROM device_media dm WHERE dm.game_id = m.id AND dm.device = ? AND dm.present = 1)",
                (f.present_on,),
            )
            if f.present_on is not None
            else None,
            (
                "EXISTS (SELECT 1 FROM device_systems ds WHERE ds.device = ? AND ds.system_id = m.system_id "
                "AND ds.available = 1)",
                (f.present_on,),
            )
            if f.present_on is not None and f.launchable
            else None,
            (_present_anywhere("m"), ()) if f.present_on is None and not f.include_unavailable else None,
            ("m.id IN (SELECT game_id FROM favorites)", ()) if f.favorites else None,
            (played_group("m") if f.played else f"NOT ({played_group('m')})", ()) if f.played is not None else None,
            (f"lower(m.system_id) IN ({_marks(len(f.ribbon))})", f.ribbon) if f.pinned and f.ribbon else None,
            (_primary_where(_tagged("genre")), (f.genre,)) if f.genre is not None else None,
            (_primary_where("p.players >= ?"), (f.players,)) if f.players is not None else None,
            (_primary_where("p.year BETWEEN ? AND ?"), (f.decade, f.decade + DECADE - 1)) if f.decade else None,
            (_primary_where(_tagged("board")), (f.board,)) if f.board is not None else None,
        ]
        where = [x for x in filters if x is not None]
        params = [p for _, ps in where for p in ps]
        clause = (
            " WHERE g.is_primary = 1 AND g.group_key IN "
            f"(SELECT m.group_key FROM games m WHERE {' AND '.join(cond for cond, _ in where)})"
        )
        return clause, params

    def query_games(self, f: GameFilter, *, offset: int, limit: int) -> tuple[list[GameRow], int]:
        """One row per group (its primary member), for groups with an offered member that passes the filter."""
        clause, params = self._tiles_where(f)
        total = int(self._conn.execute(f"SELECT COUNT(*) FROM games g{clause}", params).fetchone()[0])
        rows = self._conn.execute(
            f"{self._GAME_SELECT}{clause} ORDER BY g.sort_title, g.id LIMIT ? OFFSET ?", [*params, limit, offset]
        ).fetchall()
        return [self._game_row(r) for r in rows], total

    def pick_game(self, f: GameFilter, rng: random.Random) -> GameRow | None:
        """One tile chosen uniformly from those ``query_games`` would list, or None when there are none.

        Counts, draws an index and reads that one row, so nothing but the winner is loaded.
        """
        clause, params = self._tiles_where(f)
        total = int(self._conn.execute(f"SELECT COUNT(*) FROM games g{clause}", params).fetchone()[0])
        if total == 0:
            return None
        row = self._conn.execute(
            f"{self._GAME_SELECT}{clause} ORDER BY g.sort_title, g.id LIMIT 1 OFFSET ?", [*params, rng.randrange(total)]
        ).fetchone()
        return None if row is None else self._game_row(row)

    def facets(self, f: GameFilter) -> Facets:
        """The metadata values of the tiles ``query_games`` would list, counted by group (spec 10).

        Each kind is counted under every filter but its own, so a pressed value keeps its count and the other values
        of that kind say what choosing them instead would give. A tile counts by its primary member, as it matches.
        """

        def tags(kind: TagKind, without: GameFilter) -> list[FacetValue]:
            clause, params = self._tiles_where(without)
            rows = self._conn.execute(
                "SELECT t.value, MAX(t.label) AS label, COUNT(DISTINCT g.group_key) AS n "
                f"FROM games g JOIN game_tags t ON t.game_id = g.id AND t.kind = ?{clause} "
                "GROUP BY t.value ORDER BY lower(MAX(t.label)), t.value",
                [kind, *params],
            ).fetchall()
            return [FacetValue(r["value"], r["label"], int(r["n"])) for r in rows]

        def counts(column: str, bucket: int, without: GameFilter) -> list[tuple[int, int]]:
            clause, params = self._tiles_where(without)
            rows = self._conn.execute(
                f"SELECT g.{column} / {bucket} * {bucket} AS v, COUNT(DISTINCT g.group_key) AS n "
                f"FROM games g{clause} AND g.{column} IS NOT NULL GROUP BY v ORDER BY v",
                params,
            ).fetchall()
            return [(int(r["v"]), int(r["n"])) for r in rows]

        exact = counts("players", 1, replace(f, players=None))
        players = [FacetValue(str(n), f"{n}+ players", sum(c for v, c in exact if v >= n)) for n, _ in exact if n >= 2]
        decades = [FacetValue(str(d), f"{d}s", c) for d, c in counts("year", DECADE, replace(f, decade=None))]
        return Facets(tags("genre", replace(f, genre=None)), players, decades, tags("board", replace(f, board=None)))

    def presence(self, game_ids: Sequence[str]) -> dict[str, dict[str, PresenceRow]]:
        out: dict[str, dict[str, PresenceRow]] = {}
        if not game_ids:
            return out
        rows = self._conn.execute(
            "SELECT dm.game_id, dm.device, dm.present, COALESCE(ds.available, 0) AS available "
            "FROM device_media dm JOIN games g ON g.id = dm.game_id "
            "LEFT JOIN device_systems ds ON ds.device = dm.device AND ds.system_id = g.system_id "
            f"WHERE dm.game_id IN ({_marks(len(game_ids))})",
            list(game_ids),
        ).fetchall()
        for r in rows:
            out.setdefault(r["game_id"], {})[r["device"]] = PresenceRow(bool(r["present"]), bool(r["available"]))
        return out

    def systems_with_games(self) -> list[SystemRow]:
        rows = self._conn.execute(
            "SELECT s.id, s.name, s.manufacturer, s.release_date, COUNT(DISTINCT g.group_key) AS game_count "
            "FROM systems s JOIN games g ON g.system_id = s.id AND g.variant_rank IS NOT NULL "
            f"AND {_present_anywhere('g')} "
            "GROUP BY s.id ORDER BY s.name, s.id"
        ).fetchall()
        return [SystemRow(**dict(r)) for r in rows]

    # -- library counts (spec 10): the whole library, a handful of grouped queries and no loop over games ---------
    # A tile is a group with an offered member that some device has present: the grid's own definition, so these
    # counts and the grid's agree. The tile's "played" is the played filter's (`played_group`), its favorite is the
    # favorites filter's (an offered, present member is a favorite).

    _TILE_MEMBERS = (
        "SELECT m.id, m.system_id, m.group_key FROM games m "
        f"WHERE m.variant_rank IS NOT NULL AND {_present_anywhere('m')}"
    )

    def library_by_system(self) -> list[LibrarySystemCount]:
        """Per system with games: tiles, versions, played tiles and favorite tiles, the largest system first."""
        rows = self._conn.execute(
            f"WITH v AS ({self._TILE_MEMBERS}), t AS ("
            "SELECT v.group_key, MIN(v.system_id) AS system_id, COUNT(*) AS versions, "
            f"MAX({played_group('v')}) AS played, MAX(v.id IN (SELECT game_id FROM favorites)) AS favorite "
            "FROM v GROUP BY v.group_key) "
            "SELECT s.id, s.name, COUNT(*) AS games, SUM(t.versions) AS versions, SUM(t.played) AS played, "
            "SUM(t.favorite) AS favorites FROM t JOIN systems s ON s.id = t.system_id "
            "GROUP BY s.id ORDER BY games DESC, s.name, s.id"
        ).fetchall()
        return [LibrarySystemCount(**dict(r)) for r in rows]

    def library_by_device(self) -> list[LibraryDeviceCount]:
        """Per device name that has any tile present: the tiles it has and the tiles only it has, by name."""
        rows = self._conn.execute(
            "WITH d AS (SELECT dm.device, m.group_key FROM device_media dm JOIN games m ON m.id = dm.game_id "
            "WHERE dm.present = 1 AND m.variant_rank IS NOT NULL GROUP BY dm.device, m.group_key), "
            "n AS (SELECT group_key, COUNT(*) AS devices FROM d GROUP BY group_key) "
            "SELECT d.device, COUNT(*) AS games, SUM(n.devices = 1) AS only "
            "FROM d JOIN n ON n.group_key = d.group_key GROUP BY d.device ORDER BY d.device"
        ).fetchall()
        return [LibraryDeviceCount(**dict(r)) for r in rows]

    def library_covers(self) -> CoverCounts:
        """Tiles by the cover they show, from the ``art`` table as it stands (nothing is fetched to fill it).

        An uploaded cover on any member of the group wins, as it does when the cover is served; otherwise the
        primary's row says: found, or none (the generated tile). A tile with no row has not been looked up.
        """
        r = self._conn.execute(
            f"WITH t AS (SELECT DISTINCT group_key FROM ({self._TILE_MEMBERS})), k AS ("
            "SELECT CASE WHEN EXISTS (SELECT 1 FROM games u JOIN art au ON au.game_id = u.id "
            "WHERE u.group_key = t.group_key AND au.source = 'upload') THEN 'upload' "
            "WHEN pa.status = 'found' THEN 'found' WHEN pa.status = 'none' THEN 'none' ELSE 'new' END AS kind "
            "FROM t LEFT JOIN games p ON p.group_key = t.group_key AND p.is_primary = 1 "
            "LEFT JOIN art pa ON pa.game_id = p.id) "
            "SELECT COALESCE(SUM(kind = 'upload'), 0), COALESCE(SUM(kind = 'found'), 0), "
            "COALESCE(SUM(kind = 'none'), 0), COALESCE(SUM(kind = 'new'), 0) FROM k"
        ).fetchone()
        return CoverCounts(int(r[0]), int(r[1]), int(r[2]), int(r[3]))

    # -- ratings (spec 6.3, 10): a rating belongs to a tile, and is stored on the version it was set from -------------
    # The rating of a tile is the one row of its group's members (``_settle_ratings`` keeps it one).

    _RATED = (
        "SELECT t.group_key, t.system_id, rt.half_stars, rt.rated_at FROM "
        f"(SELECT v.group_key, MIN(v.system_id) AS system_id FROM ({_TILE_MEMBERS}) v GROUP BY v.group_key) t "
        "JOIN games rg ON rg.group_key = t.group_key JOIN ratings rt ON rt.game_id = rg.id"
    )

    def set_rating(self, game_id: str, half_stars: int, now: str) -> None:
        """Rate the tile ``game_id`` belongs to from that version: any rating on its other versions goes, in the
        same transaction, so a tile never has two. ``half_stars`` is 1 to 10 (the table refuses anything else)."""
        with self.transaction():
            self._clear_group_ratings(game_id)
            self._conn.execute(
                "INSERT INTO ratings(game_id, half_stars, rated_at) VALUES (?, ?, ?)", (game_id, half_stars, now)
            )

    def clear_rating(self, game_id: str) -> bool:
        """Remove the rating of the tile ``game_id`` belongs to; False when it has none."""
        return self._clear_group_ratings(game_id) > 0

    def _clear_group_ratings(self, game_id: str) -> int:
        return self._conn.execute(
            "DELETE FROM ratings WHERE game_id IN (SELECT m.id FROM games m "
            "WHERE m.group_key = (SELECT g.group_key FROM games g WHERE g.id = ?))",
            (game_id,),
        ).rowcount

    def _settle_ratings(self) -> None:
        """After a regroup: a tile that came to hold two rated versions keeps the one set last (ties: the later id)."""
        self._conn.execute(
            "DELETE FROM ratings WHERE game_id IN (SELECT game_id FROM ("
            "SELECT rt.game_id, ROW_NUMBER() OVER "
            "(PARTITION BY g.group_key ORDER BY rt.rated_at DESC, rt.game_id DESC) AS rn "
            "FROM ratings rt JOIN games g ON g.id = rt.game_id) WHERE rn > 1)"
        )

    def group_ratings(self, group_keys: Sequence[str]) -> dict[str, int]:
        """The rating of each of these tiles that has one, in half stars, by group key."""
        if not group_keys:
            return {}
        rows = self._conn.execute(
            "SELECT g.group_key, rt.half_stars FROM ratings rt JOIN games g ON g.id = rt.game_id "
            f"WHERE g.group_key IN ({_marks(len(group_keys))})",
            list(group_keys),
        ).fetchall()
        return {r["group_key"]: int(r["half_stars"]) for r in rows}

    def rating_counts(self) -> dict[int, int]:
        """Rated tiles (the grid's own: an offered member some device has) by rating, in half stars."""
        rows = self._conn.execute(
            f"SELECT r.half_stars, COUNT(*) AS n FROM ({self._RATED}) r GROUP BY r.half_stars"
        ).fetchall()
        return {int(r["half_stars"]): int(r["n"]) for r in rows}

    def rating_by_system(self) -> list[RatedSystem]:
        """Per system with a rated tile: how many are rated and the sum of their ratings, most rated first."""
        rows = self._conn.execute(
            f"SELECT s.id, s.name, COUNT(*) AS rated, SUM(r.half_stars) AS half_stars FROM ({self._RATED}) r "
            "JOIN systems s ON s.id = r.system_id GROUP BY s.id ORDER BY rated DESC, s.name, s.id"
        ).fetchall()
        return [RatedSystem(**dict(r)) for r in rows]

    def rated_tiles(self, *, min_half_stars: int, not_played_since: str | None, limit: int) -> list[RatedTile]:
        """Rated tiles, best first (ties: most time played, then title), at most ``limit``.

        ``min_half_stars`` keeps the ones rated at least that; ``not_played_since`` (a session start, as the play
        stats compare it) keeps only the tiles with no session at or after it, the never played among them, and
        lists those never played first, then the longest ago. One correlated read per rated tile, over the
        ``games_group`` and ``history_game`` indexes.
        """
        pending = not_played_since is not None
        rows = self._conn.execute(
            f"WITH r AS ({self._RATED}), x AS ("
            "SELECT r.group_key, r.system_id, r.half_stars, "
            "(SELECT MIN(p.id) FROM games p WHERE p.group_key = r.group_key AND p.is_primary = 1) AS pid, "
            "(SELECT COALESCE(SUM(h.play_time), 0) FROM history h JOIN games m ON m.id = h.game_id "
            "WHERE m.group_key = r.group_key) AS seconds, "
            "(SELECT MAX(h.started_at) FROM history h JOIN games m ON m.id = h.game_id "
            "WHERE m.group_key = r.group_key) AS last_played FROM r WHERE r.half_stars >= ?) "
            "SELECT p.id AS game_id, p.title, x.system_id, COALESCE(s.name, x.system_id) AS system_name, "
            "x.half_stars, x.seconds, x.last_played FROM x JOIN games p ON p.id = x.pid "
            "LEFT JOIN systems s ON s.id = x.system_id "
            "WHERE (? = 0 OR x.last_played IS NULL OR x.last_played < ?) "
            "ORDER BY x.half_stars DESC, "
            "CASE WHEN ? = 1 THEN x.last_played IS NOT NULL ELSE 0 END, "
            "CASE WHEN ? = 1 THEN x.last_played ELSE '' END, "
            "x.seconds DESC, p.sort_title, p.id LIMIT ?",
            (min_half_stars, int(pending), not_played_since or "", int(pending), int(pending), limit),
        ).fetchall()
        return [RatedTile(**dict(r)) for r in rows]

    # -- metadata (spec 6.3, 7.1, 10) ----------------------------------------------------------

    def set_game_meta(self, game_id: str, meta: GameMeta) -> None:
        """Store what a row's tags said. A field the row is silent on keeps what another device's row said, so a
        device that sends no tags (or fewer) never erases them; a kind of tag the row has replaces that kind."""
        self._conn.execute(
            "UPDATE games SET year = COALESCE(?, year), players = COALESCE(?, players), "
            "developer = COALESCE(?, developer) WHERE id = ?",
            (meta.year, meta.players, meta.developer, game_id),
        )
        for kind, pairs in (("genre", meta.genres), ("board", meta.boards)):
            if not pairs:
                continue
            self._conn.execute("DELETE FROM game_tags WHERE game_id = ? AND kind = ?", (game_id, kind))
            self._conn.executemany(
                "INSERT OR REPLACE INTO game_tags(game_id, kind, value, label) VALUES (?, ?, ?, ?)",
                [(game_id, kind, value, label) for value, label in pairs],
            )

    def game_meta(self, game_id: str) -> StoredMeta | None:
        r = self._conn.execute("SELECT year, players, developer FROM games WHERE id = ?", (game_id,)).fetchone()
        if r is None:
            return None
        tags = self._conn.execute(
            "SELECT kind, label FROM game_tags WHERE game_id = ? ORDER BY kind, lower(label), value", (game_id,)
        ).fetchall()
        return StoredMeta(
            r["year"],
            r["players"],
            r["developer"],
            [t["label"] for t in tags if t["kind"] == "genre"],
            [t["label"] for t in tags if t["kind"] == "board"],
        )

    def about(self, game_id: str) -> AboutRow | None:
        r = self._conn.execute("SELECT * FROM game_about WHERE game_id = ?", (game_id,)).fetchone()
        if r is None:
            return None
        types = tuple(t for t in str(r["image_types"]).split(",") if t)
        return AboutRow(r["game_id"], r["description"], types, r["fetched_at"])

    def set_about(self, game_id: str, description: str | None, image_types: Sequence[str], fetched_at: str) -> None:
        self._conn.execute(
            "INSERT INTO game_about(game_id, description, image_types, fetched_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(game_id) DO UPDATE SET description = excluded.description, "
            "image_types = excluded.image_types, fetched_at = excluded.fetched_at",
            (game_id, description, ",".join(image_types), fetched_at),
        )

    # -- favorites, history, launches, art ---------------------------------------------------

    def set_favorite(self, game_id: str, on: bool, now: str) -> None:
        if on:
            self._conn.execute("INSERT OR IGNORE INTO favorites(game_id, added_at) VALUES (?, ?)", (game_id, now))
        else:
            self._conn.execute("DELETE FROM favorites WHERE game_id = ?", (game_id,))

    def favorite_ids(self, game_ids: Sequence[str]) -> set[str]:
        if not game_ids:
            return set()
        rows = self._conn.execute(
            f"SELECT game_id FROM favorites WHERE game_id IN ({_marks(len(game_ids))})", list(game_ids)
        ).fetchall()
        return {r["game_id"] for r in rows}

    def upsert_history(self, device: str, entries: Sequence[HistoryRow], ingested_at: str) -> None:
        """Store sessions (one row per device and start time) and refresh ones already stored.

        A session that was still running when first read is updated, never added twice. `ingested_at` backs the
        'as of' time for an offline device.
        """
        with self.transaction():
            for e in entries:
                self._conn.execute(
                    "INSERT INTO history(device, started_at, game_id, system_id, media_name, play_time, ingested_at, "
                    "ended_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(device, started_at) DO UPDATE SET "
                    "game_id = excluded.game_id, system_id = excluded.system_id, media_name = excluded.media_name, "
                    "play_time = excluded.play_time, ingested_at = excluded.ingested_at, ended_at = excluded.ended_at",
                    (device, e.started_at, e.game_id, e.system_id, e.media_name, e.play_time, ingested_at, e.ended_at),
                )

    def stored_sessions(self, device: str, started_ats: Sequence[str]) -> dict[str, tuple[str | None, int]]:
        """(ended_at, play_time) of each given session already stored, by start time: what ingest compares against."""
        if not started_ats:
            return {}
        rows = self._conn.execute(
            "SELECT started_at, ended_at, play_time FROM history "
            f"WHERE device = ? AND started_at IN ({_marks(len(started_ats))})",
            [device, *started_ats],
        ).fetchall()
        return {r["started_at"]: (r["ended_at"], int(r["play_time"])) for r in rows}

    def recent_history(self, limit: int) -> list[HistoryRow]:
        """Every session, newest first."""
        rows = self._conn.execute(
            "SELECT device, started_at, game_id, system_id, media_name, play_time, ingested_at, ended_at FROM history "
            "ORDER BY started_at DESC, device LIMIT ?",
            (limit,),
        ).fetchall()
        return [HistoryRow(**dict(r)) for r in rows]

    def recent_distinct(self, limit: int) -> list[HistoryRow]:
        """Recently played: each device's newest session of each game (an unmatched one: of each name), newest first."""
        rows = self._conn.execute(
            "SELECT device, started_at, game_id, system_id, media_name, play_time, ingested_at, ended_at FROM ("
            "SELECT h.*, ROW_NUMBER() OVER (PARTITION BY h.device, "
            "COALESCE(h.game_id, h.system_id || '|' || h.media_name) ORDER BY h.started_at DESC) AS rn "
            "FROM history h) WHERE rn = 1 "
            "ORDER BY started_at DESC, device LIMIT ?",
            (limit,),
        ).fetchall()
        return [HistoryRow(**dict(r)) for r in rows]

    # -- play stats (spec 6.3, 10): per tile, so the versions and discs of a game count once ----------------------
    # `since` is an ISO-8601 UTC string (None: all time), compared with started_at; callers own the clock.

    _SESSIONS = (
        "SELECT h.device, h.started_at, h.ended_at, h.play_time, h.game_id, h.media_name, g.title AS game_title, "
        "COALESCE(g.system_id, h.system_id) AS system_id, "
        "COALESCE(g.group_key, 'x:' || h.system_id || '|' || lower(h.media_name)) AS tile "
        "FROM history h LEFT JOIN games g ON g.id = h.game_id WHERE h.started_at >= ?"
    )

    def played_tiles(
        self, since: str | None, order: PlayOrder, limit: int, *, continuing: bool = False
    ) -> list[PlayedTile]:
        """Tiles played in the period: total time, session count and last played, most first by `order`.

        ``continuing`` keeps only tiles a person can open: matched to a catalog game that some device has now.
        """
        where = (
            f"WHERE p.id IS NOT NULL AND EXISTS (SELECT 1 FROM games m WHERE m.group_key = t.tile "
            f"AND m.variant_rank IS NOT NULL AND {_present_anywhere('m')}) "
            if continuing
            else ""
        )
        by = {
            "time": "t.seconds DESC, t.sessions DESC, t.last_played DESC",
            "sessions": "t.sessions DESC, t.seconds DESC, t.last_played DESC",
            "recent": "t.last_played DESC",
        }[order]
        rows = self._conn.execute(
            f"WITH s AS ({self._SESSIONS}), t AS ("
            # With one MAX() in the query, SQLite takes the bare columns from the row holding the max: the last session.
            "SELECT tile, SUM(play_time) AS seconds, COUNT(*) AS sessions, MAX(started_at) AS last_played, "
            "game_id AS last_game_id, system_id, media_name FROM s GROUP BY tile) "
            "SELECT t.tile, p.id AS game_id, t.last_game_id, COALESCE(p.title, t.media_name) AS title, t.system_id, "
            "COALESCE(sy.name, t.system_id) AS system_name, t.seconds, t.sessions, t.last_played FROM t "
            "LEFT JOIN games p ON p.id = "
            "(SELECT MIN(m.id) FROM games m WHERE m.group_key = t.tile AND m.is_primary = 1) "
            f"LEFT JOIN systems sy ON sy.id = t.system_id {where}ORDER BY {by}, t.tile LIMIT ?",
            (since or "", limit),
        ).fetchall()
        return [PlayedTile(**dict(r)) for r in rows]

    def played_by_system(self, since: str | None) -> list[PlayedSlice]:
        """Time and sessions per system (the played game's own system when matched), most time first."""
        rows = self._conn.execute(
            f"WITH s AS ({self._SESSIONS}) SELECT s.system_id AS key, COALESCE(sy.name, s.system_id) AS name, "
            "SUM(s.play_time) AS seconds, COUNT(*) AS sessions FROM s LEFT JOIN systems sy ON sy.id = s.system_id "
            "GROUP BY s.system_id ORDER BY seconds DESC, sessions DESC, name, key",
            (since or "",),
        ).fetchall()
        return [PlayedSlice(**dict(r)) for r in rows]

    def played_by_device(self, since: str | None) -> list[PlayedSlice]:
        """Time and sessions per device name, most time first."""
        rows = self._conn.execute(
            f"WITH s AS ({self._SESSIONS}) SELECT s.device AS key, s.device AS name, SUM(s.play_time) AS seconds, "
            "COUNT(*) AS sessions FROM s GROUP BY s.device ORDER BY seconds DESC, sessions DESC, key",
            (since or "",),
        ).fetchall()
        return [PlayedSlice(**dict(r)) for r in rows]

    def play_totals(self, since: str | None) -> PlayTotals:
        r = self._conn.execute(
            f"WITH s AS ({self._SESSIONS}) SELECT COALESCE(SUM(play_time), 0), COUNT(*), COUNT(DISTINCT tile) FROM s",
            (since or "",),
        ).fetchone()
        return PlayTotals(int(r[0]), int(r[1]), int(r[2]))

    def recent_sessions(self, since: str | None, limit: int) -> list[SessionRow]:
        """The last sessions in the period, newest first, on every device."""
        return self._sessions(since, None, limit)

    def sessions_of_group(self, group_key: str, limit: int) -> list[SessionRow]:
        """The newest sessions of every version of one tile, over all time (the launch sheet's play history)."""
        return self._sessions(None, group_key, limit)

    def group_play(self, group_key: str) -> list[GroupPlay]:
        """Time, sessions and first and last start of a tile's sessions, per device and version, over all time.

        Reads the group's own rows through the ``games_group`` index, so opening a sheet doesn't scan every session.
        A session no catalog game matched belongs to no group and is not in any of these.
        """
        rows = self._conn.execute(
            "SELECT h.device, h.game_id, SUM(h.play_time) AS seconds, COUNT(*) AS sessions, "
            "MIN(h.started_at) AS first_started, MAX(h.started_at) AS last_started "
            "FROM history h JOIN games g ON g.id = h.game_id WHERE g.group_key = ? "
            "GROUP BY h.device, h.game_id ORDER BY h.device, h.game_id",
            (group_key,),
        ).fetchall()
        return [GroupPlay(**dict(r)) for r in rows]

    def _sessions(self, since: str | None, tile: str | None, limit: int) -> list[SessionRow]:
        rows = self._conn.execute(
            f"WITH s AS ({self._SESSIONS}) SELECT s.device, s.started_at, s.ended_at, s.play_time, s.game_id, "
            "COALESCE(s.game_title, s.media_name) AS title, s.system_id, COALESCE(sy.name, s.system_id) AS system_name "
            "FROM s LEFT JOIN systems sy ON sy.id = s.system_id WHERE (? IS NULL OR s.tile = ?) "
            "ORDER BY s.started_at DESC, s.device LIMIT ?",
            (since or "", tile, tile, limit),
        ).fetchall()
        return [SessionRow(**dict(r)) for r in rows]

    def played_groups(self, group_keys: Sequence[str]) -> set[str]:
        """Which of these groups have any session (a running one included): "is this tile played"."""
        if not group_keys:
            return set()
        rows = self._conn.execute(
            f"SELECT DISTINCT g.group_key FROM history h JOIN games g ON g.id = h.game_id "
            f"WHERE g.group_key IN ({_marks(len(group_keys))})",
            list(group_keys),
        ).fetchall()
        return {r["group_key"] for r in rows}

    def history_as_of(self, device: str) -> str | None:
        r = self._conn.execute("SELECT MAX(ingested_at) FROM history WHERE device = ?", (device,)).fetchone()
        return None if r[0] is None else str(r[0])

    def record_launch(self, device: str, game_id: str, requested_at: str, outcome: str, detail: str | None) -> None:
        self._conn.execute(
            "INSERT INTO launches(device, game_id, requested_at, outcome, detail) VALUES (?, ?, ?, ?, ?)",
            (device, game_id, requested_at, outcome, detail),
        )

    def last_ok_launch(self, device: str) -> LaunchRow | None:
        r = self._conn.execute(
            "SELECT * FROM launches WHERE device = ? AND outcome = 'ok' ORDER BY requested_at DESC, id DESC LIMIT 1",
            (device,),
        ).fetchone()
        return None if r is None else LaunchRow(**dict(r))

    def art(self, game_id: str) -> ArtRow | None:
        r = self._conn.execute("SELECT * FROM art WHERE game_id = ?", (game_id,)).fetchone()
        return None if r is None else ArtRow(**dict(r))

    def set_art(
        self,
        game_id: str,
        source: str,
        file: str | None,
        content_type: str | None,
        status: Literal["found", "none"],
        fetched_at: str,
        retry_after: str | None,
    ) -> bool:
        """Record what an automatic source found; False (nothing written) when the game has an uploaded cover.

        The WHERE makes "nothing automatic replaces an upload" (spec 8.4) a property of the table, so a resolution
        that was already running when the cover was uploaded can't overwrite it.
        """
        cur = self._conn.execute(
            "INSERT INTO art(game_id, source, file, content_type, status, fetched_at, retry_after) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(game_id) DO UPDATE SET source = excluded.source, "
            "file = excluded.file, content_type = excluded.content_type, status = excluded.status, "
            "fetched_at = excluded.fetched_at, retry_after = excluded.retry_after WHERE art.source != 'upload'",
            (game_id, source, file, content_type, status, fetched_at, retry_after),
        )
        return cur.rowcount > 0

    # -- settings chosen in the browser (spec 6.3) ---------------------------------------------

    def get_setting(self, key: str) -> object | None:
        """The stored value of one setting, decoded from its JSON; None when it was never stored or won't decode."""
        row = self._conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        if row is None:
            return None
        try:
            value: object = json.loads(row["value"])
        except ValueError:
            return None
        return value

    def has_setting(self, key: str) -> bool:
        return self._conn.execute("SELECT 1 FROM settings WHERE key = ?", (key,)).fetchone() is not None

    def set_setting(self, key: str, value: object, changed_at: str) -> None:
        """Store or replace one setting; ``value`` must be JSON-serializable."""
        self._conn.execute(
            "INSERT INTO settings(key, value, changed_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, changed_at = excluded.changed_at",
            (key, json.dumps(value, separators=(",", ":")), changed_at),
        )

    def delete_setting(self, key: str) -> bool:
        """Remove one setting; False when it wasn't stored."""
        return self._conn.execute("DELETE FROM settings WHERE key = ?", (key,)).rowcount > 0

    # -- uploaded covers (spec 8.4) ------------------------------------------------------------

    def set_upload(self, game_id: str, file: str, content_type: str, fetched_at: str) -> None:
        """Record an uploaded cover: it replaces whatever row the game had. ``file`` is relative to the uploads."""
        self._conn.execute(
            "INSERT INTO art(game_id, source, file, content_type, status, fetched_at, retry_after) "
            "VALUES (?, 'upload', ?, ?, 'found', ?, NULL) ON CONFLICT(game_id) DO UPDATE SET source = 'upload', "
            "file = excluded.file, content_type = excluded.content_type, status = 'found', "
            "fetched_at = excluded.fetched_at, retry_after = NULL",
            (game_id, file, content_type, fetched_at),
        )

    def delete_upload(self, game_id: str) -> ArtRow | None:
        """Remove a game's own uploaded cover row and return it; None when it has none."""
        with self.transaction():
            r = self._conn.execute("SELECT * FROM art WHERE game_id = ? AND source = 'upload'", (game_id,)).fetchone()
            if r is None:
                return None
            self._conn.execute("DELETE FROM art WHERE game_id = ? AND source = 'upload'", (game_id,))
        return ArtRow(**dict(r))

    def group_uploads(self, group_keys: Sequence[str]) -> list[tuple[str, ArtRow]]:
        """(group key, row) for every uploaded cover in these groups: the primary's first, then in the sheet's order."""
        if not group_keys:
            return []
        rows = self._conn.execute(
            "SELECT g.group_key AS group_key, a.* FROM art a JOIN games g ON g.id = a.game_id "
            f"WHERE a.source = 'upload' AND g.group_key IN ({_marks(len(group_keys))}) "
            "ORDER BY g.group_key, g.is_primary DESC, g.variant_rank IS NULL, g.variant_rank, g.id",
            list(group_keys),
        ).fetchall()
        out: list[tuple[str, ArtRow]] = []
        for r in rows:
            fields = dict(r)
            key = fields.pop("group_key")
            out.append((key, ArtRow(**fields)))
        return out

    def cover_upload(self, game_id: str) -> ArtRow | None:
        """The uploaded cover a game shows: its own, else another member's of its group (spec 8.4)."""
        row = self.game(game_id)
        if row is None:
            return None
        uploads = [a for _, a in self.group_uploads([row.group_key])]
        own = next((a for a in uploads if a.game_id == game_id), None)
        return own or (uploads[0] if uploads else None)
