"""Play stats (spec 6.3, 10): per tile, over a period, from every stored session.

The library has four tiles. `metroid` is one tile with two versions (USA is the primary, Europe was played last),
`zelda` and `sonic` are single games, and the sessions of `Homebrew` and a card tap match no catalog game.
"""

from datetime import UTC, datetime, timedelta

import pytest

from cartridge.catalog import Catalog
from cartridge.db import Database, HistoryRow, played_group
from cartridge.events import EventHub
from cartridge.ids import game_id
from cartridge.registry import DeviceRegistry
from cartridge.sim.harness import Simulation

NOW = datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)
STAMP = "%Y-%m-%dT%H:%M:%SZ"
T0 = "2026-11-01T00:00:00Z"


def ago(**kw: float) -> str:
    return (NOW - timedelta(**kw)).strftime(STAMP)


def since(days: int) -> str:
    return (NOW - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S")


def session(
    device: str, started: str, play: int, game: str | None, system: str = "SNES", name: str = "x", ended: bool = True
) -> HistoryRow:
    return HistoryRow(device, started, game, system, name, play, None, started if ended else None)


@pytest.fixture
def stats_db(db: Database) -> Database:
    db.upsert_system("SNES", "Super Nintendo", None, None)
    db.upsert_system("Genesis", "Genesis", None, None)
    games = [
        ("metroid-usa", "SNES", "Super Metroid"),
        ("metroid-eur", "SNES", "Super Metroid"),
        ("zelda", "SNES", "Zelda"),
        ("sonic", "Genesis", "Sonic"),
        ("gone", "SNES", "Gone"),
        ("unplayed", "SNES", "Unplayed"),
    ]
    for gid, system, title in games:
        db.upsert_game(gid, system, title, T0)
        db.upsert_device_media("family-room", gid, "ref", f"/media/{gid}.x", f"{gid}.x", T0)
    db.set_grouping(
        [
            ("metroid", "USA", 0, "metroid-usa"),
            ("metroid", "Europe", 1, "metroid-eur"),
            ("zelda", "", 0, "zelda"),
            ("sonic", "", 0, "sonic"),
            ("gone", "", 0, "gone"),
            ("unplayed", "", 0, "unplayed"),
        ]
    )
    db._conn.execute("UPDATE device_media SET present = 0 WHERE game_id = 'gone'")
    fr, office = "family-room", "office"
    db.upsert_history(
        fr,
        [
            session(fr, ago(days=1), 600, "metroid-usa"),
            session(fr, ago(days=10), 1200, "metroid-usa"),
            session(fr, ago(days=3), 5000, "zelda"),
            session(fr, ago(days=5), 100, "sonic", "Genesis"),
            session(fr, ago(days=2), 50, None, "SNES", "Homebrew"),
            session(fr, ago(days=20), 70, None, "SNES", "homebrew"),  # the same name in another case: one tile
            session(fr, ago(days=4), 30, None, "NES", "Card Game"),
            session(fr, ago(days=15), 400, "gone"),
        ],
        T0,
    )
    db.upsert_history(
        office,
        [
            session(office, ago(days=40), 3000, "metroid-usa"),
            session(office, ago(hours=12), 300, "metroid-eur"),
            session(office, ago(days=6), 100, "sonic", "Genesis"),
        ],
        T0,
    )
    return db


def by_title(tiles: list) -> dict:  # type: ignore[type-arg]
    return {t.title: t for t in tiles}


def test_most_played_by_time_counts_versions_as_one_tile(stats_db: Database) -> None:
    tiles = stats_db.played_tiles(since(7), "time", 10)
    assert [(t.title, t.seconds, t.sessions) for t in tiles] == [
        ("Zelda", 5000, 1),
        ("Super Metroid", 900, 2),
        ("Sonic", 200, 2),
        ("Homebrew", 50, 1),
        ("Card Game", 30, 1),
    ]
    metroid = by_title(tiles)["Super Metroid"]
    assert (metroid.game_id, metroid.last_game_id) == ("metroid-usa", "metroid-eur")  # the tile, and the version played
    assert metroid.last_played == ago(hours=12)


def test_most_played_by_sessions_breaks_ties_by_time(stats_db: Database) -> None:
    tiles = stats_db.played_tiles(since(7), "sessions", 10)
    assert [(t.title, t.sessions) for t in tiles] == [
        ("Super Metroid", 2),
        ("Sonic", 2),
        ("Zelda", 1),
        ("Homebrew", 1),
        ("Card Game", 1),
    ]


@pytest.mark.parametrize(
    ("days", "expected"),
    [(7, {"Super Metroid": 900}), (30, {"Super Metroid": 2100}), (None, {"Super Metroid": 5100})],
)
def test_each_period_bounds_the_time(stats_db: Database, days: int | None, expected: dict[str, int]) -> None:
    tiles = stats_db.played_tiles(None if days is None else since(days), "time", 10)
    assert {t.title: t.seconds for t in tiles if t.title in expected} == expected


def test_a_session_nothing_matched_still_counts_under_its_own_name(stats_db: Database) -> None:
    tiles = by_title(stats_db.played_tiles(None, "time", 20))
    homebrew = tiles["Homebrew"]
    assert (homebrew.game_id, homebrew.last_game_id, homebrew.seconds, homebrew.sessions) == (None, None, 120, 2)
    assert homebrew.system_name == "Super Nintendo"
    card = tiles["Card Game"]
    assert (card.game_id, card.system_id, card.system_name) == (None, "NES", "NES")  # a system the catalog lacks


def test_limit_applies(stats_db: Database) -> None:
    assert [t.title for t in stats_db.played_tiles(None, "time", 2)] == ["Super Metroid", "Zelda"]


def test_time_per_system(stats_db: Database) -> None:
    for days, expected in (
        (7, [("SNES", "Super Nintendo", 5950, 4), ("Genesis", "Genesis", 200, 2), ("NES", "NES", 30, 1)]),
        (None, [("SNES", "Super Nintendo", 10620, 8), ("Genesis", "Genesis", 200, 2), ("NES", "NES", 30, 1)]),
    ):
        got = stats_db.played_by_system(None if days is None else since(days))
        assert [(x.key, x.name, x.seconds, x.sessions) for x in got] == expected


def test_time_per_device(stats_db: Database) -> None:
    got = stats_db.played_by_device(since(30))
    assert [(x.key, x.seconds, x.sessions) for x in got] == [("family-room", 7450, 8), ("office", 400, 2)]
    assert [(x.key, x.seconds) for x in stats_db.played_by_device(None)] == [("family-room", 7450), ("office", 3400)]


def test_totals_count_tiles_once(stats_db: Database) -> None:
    week, everything = stats_db.play_totals(since(7)), stats_db.play_totals(None)
    assert (week.seconds, week.sessions, week.tiles) == (6180, 7, 5)  # the two Metroid versions are one tile
    assert (everything.seconds, everything.sessions, everything.tiles) == (10850, 11, 6)
    assert stats_db.play_totals(ago(days=-1)) == type(week)(0, 0, 0)  # nothing yet


def test_the_last_sessions_newest_first(stats_db: Database) -> None:
    got = stats_db.recent_sessions(None, 3)
    assert [(s.title, s.device) for s in got] == [
        ("Super Metroid", "office"),
        ("Super Metroid", "family-room"),
        ("Homebrew", "family-room"),
    ]
    assert got[0].game_id == "metroid-eur" and got[2].game_id is None
    assert [s.title for s in stats_db.recent_sessions(since(1), 10)] == ["Super Metroid", "Super Metroid"]


def test_sessions_of_a_group_span_its_versions(stats_db: Database) -> None:
    got = stats_db.sessions_of_group("metroid", 10)
    assert [(s.game_id, s.play_time) for s in got] == [
        ("metroid-eur", 300),
        ("metroid-usa", 600),
        ("metroid-usa", 1200),
        ("metroid-usa", 3000),
    ]
    assert stats_db.sessions_of_group("metroid", 2) == got[:2]
    assert stats_db.sessions_of_group("unplayed", 10) == []
    assert [s.title for s in stats_db.sessions_of_group("x:SNES|homebrew", 10)] == ["Homebrew", "homebrew"]


def test_which_groups_are_played(stats_db: Database) -> None:
    assert stats_db.played_groups(["metroid", "sonic", "unplayed", "nope"]) == {"metroid", "sonic"}
    assert stats_db.played_groups([]) == set()
    rows = stats_db._conn.execute(f"SELECT m.id FROM games m WHERE {played_group('m')} ORDER BY m.id").fetchall()
    assert [r["id"] for r in rows] == ["gone", "metroid-eur", "metroid-usa", "sonic", "zelda"]  # both Metroid versions


def test_continue_keeps_openable_games_newest_first(stats_db: Database) -> None:
    got = stats_db.played_tiles(None, "recent", 10, continuing=True)
    # Not Homebrew or the card (no game to open), not Gone (on no device), and each tile once.
    assert [t.title for t in got] == ["Super Metroid", "Zelda", "Sonic"]
    assert [t.game_id for t in got] == ["metroid-usa", "zelda", "sonic"]
    assert len(stats_db.played_tiles(None, "recent", 2, continuing=True)) == 2


def test_a_running_session_counts_and_does_not_double(stats_db: Database) -> None:
    before = stats_db.play_totals(None)
    start = ago(minutes=5)
    stats_db.upsert_history("family-room", [session("family-room", start, 0, "unplayed", ended=False)], T0)
    stats_db.upsert_history("family-room", [session("family-room", start, 0, "unplayed", ended=False)], T0)
    after = stats_db.play_totals(None)
    assert (after.sessions, after.tiles, after.seconds) == (before.sessions + 1, before.tiles + 1, before.seconds)
    (running,) = stats_db.sessions_of_group("unplayed", 5)
    assert running.ended_at is None


# -- the catalog's periods and labels ----------------------------------------------------------------

METROID_USA = game_id("SNES", "Super Metroid (USA).sfc")
METROID_EUR = game_id("SNES", "Super Metroid (Europe).sfc")
SONIC = game_id("Genesis", "Sonic the Hedgehog (USA, Europe).md")


@pytest.fixture
async def cat(sim: Simulation, db: Database, registry: DeviceRegistry) -> Catalog:
    """The synced simulation, with its own sessions (all months old) and these, against a fixed clock."""
    c = Catalog(db, registry, EventHub(), now=lambda: NOW)
    for name in registry.names():
        assert (await c.sync(name)).status == "ok"
    fr, office = "family-room", "office"
    db.upsert_history(
        fr,
        [
            session(fr, ago(days=1), 600, METROID_USA, name="Super Metroid"),
            session(fr, ago(days=10), 1200, METROID_USA, name="Super Metroid"),
            session(fr, ago(days=5), 100, SONIC, "Genesis", "Sonic the Hedgehog"),
            session(fr, ago(days=2), 50, None, "SNES", "Homebrew"),
            session(fr, ago(days=40), 3000, METROID_USA, name="Super Metroid"),
        ],
        T0,
    )
    db.upsert_history(office, [session(office, ago(hours=12), 300, METROID_EUR, name="Super Metroid")], T0)
    return c


@pytest.mark.anyio
async def test_the_catalog_maps_periods_to_a_window(cat: Catalog) -> None:
    week, month, everything = cat.stats("7d"), cat.stats("30d"), cat.stats("all")
    assert [(s.period, s.sessions, s.games) for s in (week, month, everything)] == [
        ("7d", 4, 3),
        ("30d", 5, 3),
        ("all", 6, 3),
    ]
    assert [s.seconds for s in (week, month, everything)] == [1050, 2250, 5250]
    metroid = week.most_time[0]
    assert (metroid.title, metroid.seconds, metroid.sessions) == ("Super Metroid", 900, 2)
    assert (metroid.game_id, metroid.last_game_id) == (METROID_USA, METROID_EUR)
    assert [p.title for p in week.most_sessions] == ["Super Metroid", "Sonic the Hedgehog", "Homebrew"]
    assert [(d.name, d.label) for d in week.devices] == [("family-room", "Family Room"), ("office", "Office")]
    assert [(r.title, r.seconds) for r in week.recent][:2] == [("Super Metroid", 300), ("Super Metroid", 600)]
    with pytest.raises(KeyError):
        cat.stats("1y")


@pytest.mark.anyio
async def test_a_device_nobody_configures_any_more_shows_its_name(cat: Catalog, db: Database) -> None:
    db.upsert_history("retired", [session("retired", ago(days=1), 10, METROID_USA)], T0)
    assert {d.name: d.label for d in cat.stats("7d").devices}["retired"] == "retired"


@pytest.mark.anyio
async def test_continue_playing_through_the_catalog(cat: Catalog) -> None:
    got = cat.continue_playing(5)
    assert [(p.title, p.game_id, p.last_game_id) for p in got][:2] == [
        ("Super Metroid", METROID_USA, METROID_EUR),
        ("Sonic the Hedgehog", SONIC, SONIC),
    ]
    assert "Homebrew" not in [p.title for p in got]  # nothing to open
    assert len(cat.continue_playing(1)) == 1
