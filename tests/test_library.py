"""Library counts (spec 10): the whole library, by tile, from tables that already exist.

`metroid` is one tile with two offered versions and one that is not offered; `gone` is on no device now.
"""

import pytest

from cartridge.db import Database, GameFilter, HistoryRow

T0 = "2026-11-01T00:00:00Z"


def played(device: str, started: str, game: str, system: str) -> HistoryRow:
    return HistoryRow(device, started, game, system, "x", 60, None, started)


@pytest.fixture
def lib_db(db: Database) -> Database:
    db.upsert_system("SNES", "Super Nintendo", None, None)
    db.upsert_system("Genesis", "Genesis", None, None)
    games = [
        ("metroid-usa", "SNES", "Super Metroid"),
        ("metroid-eur", "SNES", "Super Metroid"),
        ("metroid-hid", "SNES", "Super Metroid"),
        ("zelda", "SNES", "Zelda"),
        ("unplayed", "SNES", "Unplayed"),
        ("offonly", "SNES", "Office Only"),
        ("sonic", "Genesis", "Sonic"),
        ("gone", "SNES", "Gone"),
    ]
    for gid, system, title in games:
        db.upsert_game(gid, system, title, T0)
    for gid in ("metroid-usa", "metroid-eur", "metroid-hid", "zelda", "unplayed", "sonic", "gone"):
        db.upsert_device_media("family-room", gid, "ref", f"/media/{gid}.x", f"{gid}.x", T0)
    for gid in ("metroid-usa", "sonic", "offonly"):
        db.upsert_device_media("office", gid, "ref", f"/media/{gid}.x", f"{gid}.x", T0)
    db.set_grouping(
        [
            ("metroid", "USA", 0, "metroid-usa"),
            ("metroid", "Europe", 1, "metroid-eur"),
            ("metroid", "Hidden", None, "metroid-hid"),
            ("zelda", "", 0, "zelda"),
            ("unplayed", "", 0, "unplayed"),
            ("offonly", "", 0, "offonly"),
            ("sonic", "", 0, "sonic"),
            ("gone", "", 0, "gone"),
        ]
    )
    db._conn.execute("UPDATE device_media SET present = 0 WHERE game_id = 'gone'")
    db.upsert_history(
        "family-room",
        [
            played("family-room", "2026-11-02T00:00:00Z", "metroid-eur", "SNES"),
            played("family-room", "2026-11-03T00:00:00Z", "zelda", "SNES"),
            played("family-room", "2026-11-04T00:00:00Z", "gone", "SNES"),
        ],
        T0,
    )
    db.upsert_history("office", [played("office", "2026-11-05T00:00:00Z", "sonic", "Genesis")], T0)
    db.set_favorite("metroid-eur", True, T0)  # a favorite version makes its tile a favorite
    db.set_favorite("sonic", True, T0)
    db.set_favorite("gone", True, T0)  # on no device: not in the library
    return db


def test_per_system_counts_tiles_once_and_versions_in_full(lib_db: Database) -> None:
    rows = {r.id: r for r in lib_db.library_by_system()}
    assert [r.id for r in lib_db.library_by_system()] == ["SNES", "Genesis"]  # the largest first
    snes, genesis = rows["SNES"], rows["Genesis"]
    assert (snes.name, snes.games, snes.versions, snes.played, snes.favorites) == ("Super Nintendo", 4, 5, 2, 1)
    assert (genesis.games, genesis.versions, genesis.played, genesis.favorites) == (1, 1, 1, 1)


def test_the_counts_are_the_grids_and_the_played_filters(lib_db: Database) -> None:
    rows = lib_db.library_by_system()
    for r in rows:
        everything = lib_db.query_games(GameFilter(system=r.id), offset=0, limit=100)[1]
        yes = lib_db.query_games(GameFilter(system=r.id, played=True), offset=0, limit=100)[1]
        no = lib_db.query_games(GameFilter(system=r.id, played=False), offset=0, limit=100)[1]
        fav = lib_db.query_games(GameFilter(system=r.id, favorites=True), offset=0, limit=100)[1]
        assert (r.games, r.played, r.favorites) == (everything, yes, fav)
        assert r.played + no == r.games
    assert {s.id: s.game_count for s in lib_db.systems_with_games()} == {r.id: r.games for r in rows}


def test_per_device_tiles_and_the_tiles_only_it_has(lib_db: Database) -> None:
    got = {d.device: (d.games, d.only) for d in lib_db.library_by_device()}
    # family-room: metroid, zelda, unplayed, sonic (the hidden version adds no tile); office: metroid, sonic, offonly.
    assert got == {"family-room": (4, 2), "office": (3, 1)}


def test_covers_by_kind_with_an_upload_on_any_version_winning(lib_db: Database) -> None:
    c = lib_db.library_covers()
    assert (c.uploaded, c.found, c.generated, c.not_looked_up) == (0, 0, 0, 5)  # nothing looked up yet
    lib_db.set_art("metroid-usa", "libretro", "a.png", "image/png", "found", T0, None)
    lib_db.set_upload("metroid-eur", "u.png", "image/png", T0)  # on a version that is not the tile's own
    lib_db.set_art("zelda", "libretro", None, None, "none", T0, "2026-12-01T00:00:00Z")
    lib_db.set_art("sonic", "device", "s.png", "image/png", "found", T0, None)
    lib_db.set_art("gone", "device", "g.png", "image/png", "found", T0, None)  # not in the library
    c = lib_db.library_covers()
    assert (c.uploaded, c.found, c.generated, c.not_looked_up) == (1, 1, 1, 2)
    assert c.uploaded + c.found + c.generated + c.not_looked_up == 5


def test_an_empty_library_is_all_zeros(db: Database) -> None:
    assert db.library_by_system() == [] and db.library_by_device() == []
    c = db.library_covers()
    assert (c.uploaded, c.found, c.generated, c.not_looked_up) == (0, 0, 0, 0)
