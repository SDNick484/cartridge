"""Ratings (spec 6.3, 10): half stars on a tile, stored on a version, and the figures the Stats page shows.

`metroid` is one tile with two offered versions, `zelda`, `sonic` and `unplayed` are single games, and `gone` is on no
device now. A fixed clock makes "not played in the last 90 days" exact.
"""

import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from cartridge.catalog import Catalog
from cartridge.config import Devices
from cartridge.db import Database, GameFilter, HistoryRow
from cartridge.events import EventHub
from cartridge.registry import DeviceRegistry

NOW = datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)
T0 = "2026-11-01T00:00:00Z"
T1 = "2026-11-02T00:00:00Z"
T2 = "2026-11-03T00:00:00Z"


def ago(days: int) -> str:
    return (NOW - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def session(started: str, play: int, game: str, system: str = "SNES") -> HistoryRow:
    return HistoryRow("family-room", started, game, system, "x", play, None, started)


@pytest.fixture
def rated_db(db: Database) -> Database:
    db.upsert_system("SNES", "Super Nintendo", None, None)
    db.upsert_system("Genesis", "Genesis", None, None)
    games = [
        ("metroid-usa", "SNES", "Super Metroid"),
        ("metroid-eur", "SNES", "Super Metroid"),
        ("zelda", "SNES", "Zelda"),
        ("unplayed", "SNES", "Unplayed"),
        ("sonic", "Genesis", "Sonic"),
        ("gone", "SNES", "Gone"),
    ]
    for gid, system, title in games:
        db.upsert_game(gid, system, title, T0)
        db.upsert_device_media("family-room", gid, "ref", f"/media/{gid}.x", f"{gid}.x", T0)
    db.set_grouping(
        [
            ("metroid", "USA", 0, "metroid-usa"),
            ("metroid", "Europe", 1, "metroid-eur"),
            ("zelda", "", 0, "zelda"),
            ("unplayed", "", 0, "unplayed"),
            ("sonic", "", 0, "sonic"),
            ("gone", "", 0, "gone"),
        ]
    )
    db._conn.execute("UPDATE device_media SET present = 0 WHERE game_id = 'gone'")
    return db


def stored(db: Database) -> dict[str, int]:
    return {r["game_id"]: r["half_stars"] for r in db._conn.execute("SELECT * FROM ratings")}


# -- the table ------------------------------------------------------------------------------------


def test_migration_creates_an_empty_ratings_table(db: Database) -> None:
    assert db._conn.execute("PRAGMA user_version").fetchone()[0] == 7
    assert db._conn.execute("SELECT COUNT(*) FROM ratings").fetchone()[0] == 0
    cols = {r["name"]: r["type"] for r in db._conn.execute("PRAGMA table_info(ratings)")}
    assert cols == {"game_id": "TEXT", "half_stars": "INTEGER", "rated_at": "TEXT"}


def test_the_table_refuses_a_rating_outside_one_to_ten(rated_db: Database) -> None:
    for bad in (0, 11, -1):
        with pytest.raises(sqlite3.IntegrityError):
            rated_db._conn.execute("INSERT INTO ratings VALUES ('zelda', ?, ?)", (bad, T0))


def test_an_upgraded_database_keeps_what_it_had(tmp_path) -> None:  # type: ignore[no-untyped-def]
    path = tmp_path / "old.db"
    db = Database.open(path)
    db.upsert_system("SNES", "Super Nintendo", None, None)
    db.upsert_game("zelda", "SNES", "Zelda", T0)
    db.set_favorite("zelda", True, T0)
    db._conn.execute("DROP TABLE ratings")
    db._conn.execute("PRAGMA user_version = 6")
    db.close()
    again = Database.open(path)
    assert again.favorite_ids(["zelda"]) == {"zelda"}
    assert again._conn.execute("SELECT COUNT(*) FROM ratings").fetchone()[0] == 0
    again.close()


# -- set, change, clear ---------------------------------------------------------------------------


def test_set_change_and_clear(rated_db: Database) -> None:
    db = rated_db
    assert db.group_ratings(["zelda"]) == {}
    db.set_rating("zelda", 7, T0)
    assert db.group_ratings(["zelda", "sonic"]) == {"zelda": 7}
    db.set_rating("zelda", 10, T1)  # a change replaces it
    assert stored(db) == {"zelda": 10}
    assert db.clear_rating("zelda") is True
    assert stored(db) == {} and db.clear_rating("zelda") is False


def test_a_second_version_replaces_the_first_on_the_same_tile(rated_db: Database) -> None:
    db = rated_db
    db.set_rating("metroid-usa", 6, T0)
    db.set_rating("metroid-eur", 9, T1)
    assert stored(db) == {"metroid-eur": 9}
    assert db.group_ratings(["metroid"]) == {"metroid": 9}
    db.set_rating("metroid-usa", 3, T2)  # and back again: still one
    assert stored(db) == {"metroid-usa": 3}


def test_clearing_by_any_version_clears_the_tile(rated_db: Database) -> None:
    rated_db.set_rating("metroid-eur", 9, T0)
    assert rated_db.clear_rating("metroid-usa") is True
    assert stored(rated_db) == {}


def test_a_rating_on_one_tile_leaves_the_others(rated_db: Database) -> None:
    rated_db.set_rating("zelda", 8, T0)
    rated_db.set_rating("sonic", 2, T0)
    rated_db.set_rating("metroid-usa", 5, T0)
    assert stored(rated_db) == {"zelda": 8, "sonic": 2, "metroid-usa": 5}


def test_a_regroup_that_joins_two_rated_versions_keeps_the_newer(rated_db: Database) -> None:
    db = rated_db
    db.set_rating("unplayed", 4, T0)
    db.set_rating("zelda", 9, T1)  # two tiles, each rated
    db.set_grouping([("zelda", "Prototype", 1, "unplayed")])  # a regroup puts them in one tile
    assert stored(db) == {"zelda": 9}
    assert db.group_ratings(["zelda"]) == {"zelda": 9}
    # The other way round: the one rated first is the older one.
    db.set_rating("sonic", 3, T2)
    db.set_rating("zelda", 5, T0)  # older than sonic's
    db.set_grouping([("sonic", "Beta", 1, "zelda"), ("sonic", "", 0, "sonic")])
    assert stored(db) == {"sonic": 3}


def test_a_tie_in_time_keeps_one(rated_db: Database) -> None:
    rated_db.set_rating("unplayed", 4, T0)
    rated_db.set_rating("zelda", 9, T0)
    rated_db.set_grouping([("zelda", "Prototype", 1, "unplayed")])
    assert len(stored(rated_db)) == 1


def test_a_game_that_left_the_catalog_and_came_back_keeps_its_rating(rated_db: Database) -> None:
    db = rated_db
    db.set_rating("zelda", 8, T0)
    assert db.mark_missing("family-room", "another-run") > 0  # every file is gone from the device
    assert db.query_games(GameFilter(), offset=0, limit=50)[1] == 0  # hidden from the grid meanwhile
    assert stored(db) == {"zelda": 8}  # games are never deleted, so neither is what was said of them
    db.upsert_device_media("family-room", "zelda", "ref", "/media/zelda.x", "zelda.x", T2)
    db.upsert_game("zelda", "SNES", "Zelda", T2)
    assert db.group_ratings(["zelda"]) == {"zelda": 8}


# -- the figures ----------------------------------------------------------------------------------


@pytest.fixture
def cat(rated_db: Database) -> Catalog:
    return Catalog(rated_db, DeviceRegistry(Devices((), ())), EventHub(), now=lambda: NOW)


def test_nothing_rated_is_zeros_and_no_average(cat: Catalog) -> None:
    r = cat.ratings()
    assert (r.rated, r.average, r.counts) == (0, None, [0] * 10)
    assert r.top == [] and r.systems == [] and r.revisit == []


def test_counts_average_and_systems_count_tiles_the_grid_shows(cat: Catalog) -> None:
    db = cat.db
    db.set_rating("metroid-eur", 9, T0)  # 4.5 stars on a version that is not the tile's primary
    db.set_rating("zelda", 7, T0)  # 3.5
    db.set_rating("sonic", 10, T0)  # 5
    db.set_rating("gone", 10, T0)  # on no device: not in the library, so not in the figures
    r = cat.ratings()
    assert r.rated == 3 and r.average == round((4.5 + 3.5 + 5) / 3, 2)
    assert r.counts == [0, 0, 0, 0, 0, 0, 1, 0, 1, 1]
    assert [(s.id, s.rated, s.average) for s in r.systems] == [("SNES", 2, 4.0), ("Genesis", 1, 5.0)]


def test_top_rated_breaks_ties_by_time_played_then_title(cat: Catalog) -> None:
    db = cat.db
    db.upsert_history(
        "family-room",
        [session(ago(1), 600, "zelda"), session(ago(2), 900, "metroid-usa"), session(ago(3), 900, "metroid-eur")],
        T0,
    )
    for gid in ("zelda", "unplayed", "sonic", "metroid-usa"):
        db.set_rating(gid, 8, T0)
    db.set_rating("sonic", 10, T0)
    top = cat.ratings().top
    metroid = cat.game("metroid-usa").id  # type: ignore[union-attr]  # the catalog's own regroup picked the primary
    # Sonic is the only five; then the four-star tiles: Super Metroid (1800 s, both versions), Zelda (600), and the
    # unplayed one last. The tile opens by its primary member.
    assert [(t.title, t.stars, t.seconds, t.game_id) for t in top] == [
        ("Sonic", 5.0, 0, "sonic"),
        ("Super Metroid", 4.0, 1800, metroid),
        ("Zelda", 4.0, 600, "zelda"),
        ("Unplayed", 4.0, 0, "unplayed"),
    ]
    db.set_rating("zelda", 8, T1)
    db.upsert_system("NES", "NES", None, None)
    for title in ("Aaa", "Bbb"):  # equal rating and time: by title
        db.upsert_game(title.lower(), "NES", title, T0)
        db.upsert_device_media("family-room", title.lower(), "r", f"/m/{title}", title, T0)
        db.set_rating(title.lower(), 8, T0)
    db.set_grouping([("aaa", "", 0, "aaa"), ("bbb", "", 0, "bbb")])
    titles = [t.title for t in cat.ratings().top]
    assert titles.index("Aaa") < titles.index("Bbb") < titles.index("Unplayed")


def test_the_top_list_is_capped(cat: Catalog) -> None:
    db = cat.db
    for i in range(14):
        db.upsert_game(f"g{i:02}", "SNES", f"Game {i:02}", T0)
        db.upsert_device_media("family-room", f"g{i:02}", "r", f"/m/{i}", f"{i}.x", T0)
        db.set_grouping([(f"g{i:02}", "", 0, f"g{i:02}")])
        db.set_rating(f"g{i:02}", 6, T0)
    assert len(cat.ratings().top) == 10 and cat.ratings().rated == 14


def test_revisit_is_four_stars_or_more_not_played_in_ninety_days(cat: Catalog) -> None:
    db = cat.db
    db.upsert_history(
        "family-room",
        [
            session(ago(30), 60, "zelda"),  # played lately: not a thing to go back to
            session(ago(100), 60, "metroid-eur"),  # the tile was last played 100 days ago
            session(ago(200), 60, "sonic", "Genesis"),
        ],
        T0,
    )
    db.set_rating("zelda", 10, T0)
    db.set_rating("metroid-usa", 8, T0)  # four stars exactly counts
    db.set_rating("sonic", 9, T0)
    db.set_rating("unplayed", 8, T0)  # never played counts as not played in 90 days
    low = "gone"
    db.set_rating(low, 10, T0)  # not in the library
    revisit = cat.ratings().revisit
    # Best first; at the same rating the never played first, then the longest ago.
    assert [(t.title, t.stars, t.last_played) for t in revisit] == [
        ("Sonic", 4.5, ago(200)),
        ("Unplayed", 4.0, None),
        ("Super Metroid", 4.0, ago(100)),
    ]
    db.set_rating("unplayed", 7, T1)  # three and a half: not one to go back to
    assert "Unplayed" not in [t.title for t in cat.ratings().revisit]


def test_a_session_exactly_ninety_days_ago_counts_as_played(cat: Catalog) -> None:
    cat.db.upsert_history("family-room", [session(ago(90), 60, "zelda")], T0)
    cat.db.set_rating("zelda", 10, T0)
    assert cat.ratings().revisit == []


def test_the_catalog_rates_and_clears(cat: Catalog) -> None:
    assert cat.set_rating("metroid-eur", 3.5) is True
    assert cat.game("metroid-usa") is not None and cat.game("metroid-usa").rating == 3.5  # type: ignore[union-attr]
    assert cat.set_rating("nope", 3.5) is False
    assert cat.clear_rating("metroid-usa") is True and cat.clear_rating("metroid-usa") is False
    assert cat.game("metroid-usa").rating is None  # type: ignore[union-attr]
