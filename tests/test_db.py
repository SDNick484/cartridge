import random
import sqlite3
from pathlib import Path

import pytest

from cartridge.db import _MIGRATIONS, Database, GameFilter, HistoryRow, fts_query

T0 = "2026-11-07T10:00:00Z"
T1 = "2026-11-07T11:00:00Z"
T2 = "2026-11-07T12:00:00Z"


@pytest.fixture
def db() -> Database:
    d = Database.memory()
    d.upsert_system("snes", "Super Nintendo", "Nintendo", "1990-11-21")
    d.upsert_system("genesis", "Genesis", "Sega", None)
    return d


def add(db: Database, gid: str, title: str, system: str = "snes", device: str | None = "family-room") -> None:
    db.upsert_game(gid, system, title, T0)
    if device:
        db.upsert_device_media(device, gid, f"ref-{gid}", f"/media/{gid}.sfc", f"{gid}.sfc", T0)


def titles(db: Database, **kw: object) -> list[str]:
    paging = {"offset": kw.pop("offset", 0), "limit": kw.pop("limit", 100)}
    rows, _total = db.query_games(GameFilter(**kw), **paging)  # type: ignore[arg-type]
    return [r.title for r in rows]


def test_a_database_from_before_covers_gains_an_unknown_has_cover(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path, isolation_level=None)
    conn.executescript("BEGIN;\n" + "\n".join(_MIGRATIONS[:2]) + "\nPRAGMA user_version = 2;\nCOMMIT;")
    conn.execute("INSERT INTO systems(id, name) VALUES ('SNES', 'Super Nintendo')")
    conn.execute(
        "INSERT INTO games(id, system_id, title, sort_title, first_seen, updated_at) "
        "VALUES ('g1', 'SNES', 'A', 'a', 't', 't')"
    )
    conn.execute(
        "INSERT INTO device_media(device, game_id, media_ref, abs_path, rel_path, present, synced_at) "
        "VALUES ('family-room', 'g1', 'r', '/media/fat/a.sfc', 'a.sfc', 1, 't')"
    )
    conn.close()
    d = Database.open(path)
    media = d.device_media("family-room", "g1")
    assert media is not None and media.present and media.has_cover is None  # unknown until the next sync
    d.upsert_device_media("family-room", "g1", "r", "/media/fat/a.sfc", "a.sfc", T1, True)
    media = d.device_media("family-room", "g1")
    assert media is not None and media.has_cover is True
    d.upsert_device_media("family-room", "g1", "r", "/media/fat/a.sfc", "a.sfc", T2)
    media = d.device_media("family-room", "g1")
    assert media is not None and media.has_cover is None  # a row that doesn't say replaces what was said
    d.close()


def test_migrates_to_the_latest_version(tmp_path: Path) -> None:
    path = tmp_path / "sub" / "c.db"
    d = Database.open(path)
    assert d.ping()
    assert d._conn.execute("PRAGMA user_version").fetchone()[0] == len(_MIGRATIONS)
    assert d._conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert d._conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    d.upsert_system("snes", "Super Nintendo", None, None)
    d.close()
    again = Database.open(path)  # would raise "table already exists" if migrations re-ran
    assert again._conn.execute("SELECT id FROM systems").fetchone()[0] == "snes"
    again.close()


def test_a_database_from_before_settings_gains_the_table(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    old = sqlite3.connect(path, isolation_level=None)
    for n, script in enumerate(_MIGRATIONS[:5], start=1):
        old.executescript(f"BEGIN;\n{script}\nPRAGMA user_version = {n};\nCOMMIT;")
    old.close()
    assert len(_MIGRATIONS) >= 6
    d = Database.open(path)
    assert d.get_setting("ribbon") is None
    d.set_setting("ribbon", ["SNES"], T0)
    columns = [r[1] for r in d._conn.execute("PRAGMA table_info(settings)")]
    assert columns == ["key", "value", "changed_at"]
    d.close()


def test_a_database_from_before_stats_gains_the_session_end(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    old = sqlite3.connect(path, isolation_level=None)
    for n, script in enumerate(_MIGRATIONS[:2], start=1):
        old.executescript(f"BEGIN;\n{script}\nPRAGMA user_version = {n};\nCOMMIT;")
    old.execute(
        "INSERT INTO history(device, started_at, system_id, media_name, play_time) VALUES ('a', ?, 's', 'N', 5)", (T0,)
    )
    old.close()
    d = Database.open(path)
    (row,) = d.recent_history(10)
    assert (row.started_at, row.play_time, row.ended_at) == (T0, 5, None)  # kept; its end is read on the next ingest
    d.close()


def test_upsert_game_reports_new_once(db: Database) -> None:
    assert db.upsert_game("g1", "snes", "The Game", T0) is True
    assert db.upsert_game("g1", "snes", "Game, The Renamed", T1) is False
    g = db.game("g1")
    assert g is not None
    assert g.first_seen == T0
    assert g.updated_at == T1
    assert g.title == "Game, The Renamed"
    assert g.sort_title == "game, the renamed"
    assert g.system_name == "Super Nintendo"
    assert db.game("nope") is None


def test_mark_missing_only_flips_unseen_on_that_device(db: Database) -> None:
    add(db, "g1", "One")
    add(db, "g2", "Two")
    db.upsert_device_media("office", "g1", "r", "/o/g1", "g1", T0)
    db.upsert_device_media("family-room", "g1", "r2", "/media/g1.sfc", "g1.sfc", T2)  # seen in the new run
    assert db.mark_missing("family-room", T2) == 1
    assert db.device_media("family-room", "g1").present is True  # type: ignore[union-attr]
    assert db.device_media("family-room", "g2").present is False  # type: ignore[union-attr]
    assert db.device_media("office", "g1").present is True  # type: ignore[union-attr]
    assert db.mark_missing("family-room", T2) == 0
    db.upsert_device_media("family-room", "g2", "r3", "/media/g2.sfc", "g2.sfc", T2)
    assert db.device_media("family-room", "g2").present is True  # type: ignore[union-attr]
    assert db.game_id_for_path("family-room", "/media/g2.sfc") == "g2"
    assert db.game_id_for_path("family-room", "/nope") is None
    assert db.device_media("family-room", "zz") is None


def test_query_hides_games_present_nowhere_unless_asked(db: Database) -> None:
    add(db, "g1", "Here")
    add(db, "g2", "Gone")
    db.mark_missing("family-room", T1)
    db.upsert_device_media("family-room", "g1", "r", "/p", "p", T2)
    assert titles(db) == ["Here"]
    assert titles(db, include_unavailable=True) == ["Gone", "Here"]
    assert [s.id for s in db.systems_with_games()] == ["snes"]
    db.mark_missing("family-room", T2 + "z")
    assert db.systems_with_games() == []


def test_query_present_on_and_system_filters(db: Database) -> None:
    add(db, "g1", "Alpha")
    add(db, "g2", "Beta", device="office")
    add(db, "g3", "Charlie", system="genesis")
    add(db, "g4", "Delta")
    add(db, "g5", "Echo")
    assert titles(db, present_on="office") == ["Beta"]
    assert titles(db, system="genesis") == ["Charlie"]
    rows, total = db.query_games(GameFilter(), offset=1, limit=2)
    assert total == 5
    assert [r.title for r in rows] == ["Beta", "Charlie"]
    assert [r.system_name for r in rows] == ["Super Nintendo", "Genesis"]
    systems = {s.id: s.game_count for s in db.systems_with_games()}
    assert systems == {"snes": 4, "genesis": 1}


def test_query_orders_by_sort_title_then_id(db: Database) -> None:
    add(db, "b", "The Same")
    add(db, "a", "Same")
    add(db, "c", "Zed")
    rows, _ = db.query_games(GameFilter(), offset=0, limit=10)
    assert [r.id for r in rows] == ["a", "b", "c"]


def test_search_matches_accents_and_prefix(db: Database) -> None:
    add(db, "g1", "Façade & Friends: Part II")
    add(db, "g2", "Other")
    for q in ("facade", "fri", "Part II", "  FAÇADE  part "):
        assert titles(db, q=q) == ["Façade & Friends: Part II"], q
    assert titles(db, q="zzz") == []
    assert titles(db, q="   ") == ["Façade & Friends: Part II", "Other"]
    db.upsert_game("g1", "snes", "Renamed", T1)
    assert titles(db, q="facade") == []
    assert titles(db, q="renam") == ["Renamed"]


@pytest.mark.parametrize("q", ['"', "*", "AND", "c:", "NEAR(", "'", "-", '"a" OR', "a*b"])
def test_search_survives_fts_syntax(db: Database, q: str) -> None:
    add(db, "g1", "Alpha")
    titles(db, q=q)  # must not raise


def test_fts_query() -> None:
    assert fts_query('a "b') == '"a"* """b"*'
    assert fts_query("  ") is None
    assert fts_query("") is None


def test_filters_favorites(db: Database) -> None:
    add(db, "g1", "Alpha")
    add(db, "g2", "Beta")
    db.set_favorite("g2", True, T0)
    assert titles(db, favorites=True) == ["Beta"]


def test_transaction_rolls_back(db: Database) -> None:
    with pytest.raises(RuntimeError), db.transaction():
        db.upsert_system("nes", "NES", None, None)
        raise RuntimeError("boom")
    assert db._conn.execute("SELECT COUNT(*) FROM systems WHERE id = 'nes'").fetchone()[0] == 0
    with db.transaction():
        db.upsert_system("nes", "NES", None, None)
    assert db._conn.execute("SELECT COUNT(*) FROM systems WHERE id = 'nes'").fetchone()[0] == 1


def test_presence_and_device_systems(db: Database) -> None:
    add(db, "g1", "Alpha")
    db.upsert_device_media("office", "g1", "r", "/o", "o", T0)
    db.set_device_system("family-room", "snes", True, 10, T0)
    db.set_device_system("office", "snes", True, 3, T0)
    db.set_device_system("office", "snes", False, 0, T1)  # upsert
    db.mark_missing("office", T2)
    p = db.presence(["g1", "zz"])
    assert set(p) == {"g1"}
    assert p["g1"]["family-room"].present is True
    assert p["g1"]["family-room"].system_available is True
    assert p["g1"]["office"].present is False
    assert p["g1"]["office"].system_available is False
    assert db.presence([]) == {}


def test_favorites_roundtrip(db: Database) -> None:
    add(db, "g1", "Alpha")
    add(db, "g2", "Beta")
    db.set_favorite("g1", True, T0)
    db.set_favorite("g1", True, T1)  # idempotent
    assert db.favorite_ids(["g1", "g2"]) == {"g1"}
    db.set_favorite("g1", False, T2)
    assert db.favorite_ids(["g1", "g2"]) == set()
    assert db.favorite_ids([]) == set()


def test_recent_history_merges_devices_newest_first(db: Database) -> None:
    add(db, "g1", "Alpha")

    def row(device: str, started: str, game: str | None, name: str, play: int = 5) -> HistoryRow:
        return HistoryRow(device, started, game, "snes", name, play, None)

    db.upsert_history(
        "family-room", [row("family-room", T0, "g1", "Alpha"), row("family-room", T2, None, "Menu Pick")], T2
    )
    db.upsert_history("office", [row("office", T1, "g1", "Alpha")], T1)
    db.upsert_history("office", [row("office", T1, "g1", "Alpha", play=9)], T2 + "x")  # same key: updated
    got = db.recent_history(10)
    assert [(h.device, h.started_at) for h in got] == [("family-room", T2), ("office", T1), ("family-room", T0)]
    assert got[0].game_id is None
    assert got[1].play_time == 9
    assert [h.device for h in db.recent_history(2)] == ["family-room", "office"]
    assert db.history_as_of("office") == T2 + "x"
    assert db.history_as_of("family-room") == T2
    assert db.history_as_of("nobody") is None


def test_last_ok_launch_ignores_failures(db: Database) -> None:
    add(db, "g1", "Alpha")
    add(db, "g2", "Beta")
    assert db.last_ok_launch("family-room") is None
    db.record_launch("family-room", "g1", T0, "ok", None)
    db.record_launch("family-room", "g2", T1, "ok", None)
    db.record_launch("family-room", "g1", T2, "timeout", "no answer")
    db.record_launch("office", "g1", T2, "ok", None)
    last = db.last_ok_launch("family-room")
    assert last is not None
    assert (last.game_id, last.requested_at, last.outcome) == ("g2", T1, "ok")


def test_sync_runs(db: Database) -> None:
    assert db.last_sync("family-room") is None
    r1 = db.start_sync_run("family-room", T0)
    db.finish_sync_run(r1, T1, "ok", 10, 4, 1, None)
    r2 = db.start_sync_run("family-room", T1)
    db.finish_sync_run(r2, T2, "failed", 0, 0, 0, "No answer from Family Room.")
    r3 = db.start_sync_run("family-room", T2)
    last = db.last_sync("family-room")
    assert last is not None and last.id == r3 and last.status == "running" and last.finished_at is None
    db.finish_sync_run(r3, T2, "failed", 0, 0, 0, "x")
    last = db.last_sync("family-room")
    assert last is not None and last.error == "x"
    good = db.last_good_sync("family-room")
    assert good is not None
    assert (good.id, good.status, good.seen, good.added, good.missing) == (r1, "ok", 10, 4, 1)
    assert db.last_good_sync("office") is None


def test_art_roundtrip(db: Database) -> None:
    add(db, "g1", "Alpha")
    assert db.art("g1") is None
    db.set_art("g1", "libretro", None, None, "none", T0, T2)
    a = db.art("g1")
    assert a is not None and a.status == "none" and a.retry_after == T2 and a.file is None
    db.set_art("g1", "zaparoo", "ab/g1.png", "image/png", "found", T1, None)
    a = db.art("g1")
    assert a is not None and (a.source, a.file, a.content_type, a.status, a.retry_after) == (
        "zaparoo",
        "ab/g1.png",
        "image/png",
        "found",
        None,
    )


def test_search_survives_vacuum(db: Database) -> None:
    for gid, title in (("g1", "Alpha Quest"), ("g2", "Beta Quest"), ("g3", "Gamma Quest"), ("g4", "Delta Quest")):
        add(db, gid, title)
    db._conn.execute("DELETE FROM device_media WHERE game_id = 'g1'")
    db._conn.execute("DELETE FROM games WHERE id = 'g1'")  # leaves a gap that VACUUM closes on a TEXT-keyed table
    db._conn.commit()
    db._conn.execute("VACUUM")
    for q, want in (("gamma", "Gamma Quest"), ("delta", "Delta Quest"), ("beta", "Beta Quest")):
        assert titles(db, q=q) == [want], q
    assert titles(db, q="alpha") == []


def test_games_rowid_is_an_integer_key(db: Database) -> None:
    pk = [r["name"] for r in db._conn.execute("PRAGMA table_info(games)") if r["pk"]]
    assert pk == ["seq"]  # FTS rows must follow a key VACUUM can't renumber
    assert any(r["unique"] for r in db._conn.execute("PRAGMA index_list(games)"))


def test_ping_fails_on_a_corrupt_database(tmp_path: Path) -> None:
    path = tmp_path / "c.db"
    d = Database.open(path)
    d.upsert_system("snes", "Super Nintendo", None, None)
    for i in range(200):
        add(d, f"g{i}", f"Game {i} " + "x" * 200)
    d.close()
    with sqlite3.connect(path) as conn:
        root = conn.execute("SELECT rootpage FROM sqlite_master WHERE name = 'games'").fetchone()[0]
        page = conn.execute("PRAGMA page_size").fetchone()[0]
    with path.open("r+b") as f:  # trash the games table's root page; the schema stays readable
        f.seek((root - 1) * page)
        f.write(b"\xa5" * page)
    corrupt = Database.open(path)
    assert not corrupt.ping()


def test_ping_reruns_quick_check_at_most_once_a_minute(db: Database) -> None:
    now = [100.0]
    db._clock = lambda: now[0]
    statements: list[str] = []
    db._conn.set_trace_callback(statements.append)
    checks = lambda: sum("quick_check" in s for s in statements)  # noqa: E731
    assert db.ping() and db.ping()
    assert checks() == 1  # /healthz is polled, and the remote one answers before auth: no full scan per probe
    now[0] += 61
    assert db.ping()
    assert checks() == 2


# -- pick_game (spec 7.4) ---------------------------------------------------------------------------


def picks(db: Database, f: GameFilter, n: int = 200, seed: int = 7) -> set[str]:
    rng = random.Random(seed)
    found = set()
    for _ in range(n):
        row = db.pick_game(f, rng)
        assert row is not None
        found.add(row.id)
    return found


def test_pick_satisfies_the_filter_and_every_eligible_tile_can_come_up(db: Database) -> None:
    for gid, title, system in (("a", "Alpha", "snes"), ("b", "Beta", "snes"), ("c", "Charlie", "snes")):
        add(db, gid, title, system)
    add(db, "g", "Gamma", "genesis")
    add(db, "o", "Omega", device="office")
    assert picks(db, GameFilter()) == {"a", "b", "c", "g", "o"}
    assert picks(db, GameFilter(system="snes")) == {"a", "b", "c", "o"}
    assert picks(db, GameFilter(system="genesis")) == {"g"}
    assert picks(db, GameFilter(present_on="office")) == {"o"}
    assert picks(db, GameFilter(system="snes", present_on="family-room")) == {"a", "b", "c"}
    assert picks(db, GameFilter(q="bet")) == {"b"}
    db.set_favorite("c", True, T0)
    db.set_favorite("g", True, T0)
    assert picks(db, GameFilter(favorites=True)) == {"c", "g"}
    assert picks(db, GameFilter(favorites=True, system="snes")) == {"c"}


def test_pick_is_reproducible_from_a_seed_and_uniform_over_tiles(db: Database) -> None:
    for gid in "abcd":
        add(db, gid, gid.upper())
    first = [db.pick_game(GameFilter(), r).id for r in [random.Random(3)] for _ in range(5)]  # type: ignore[union-attr]
    again = [db.pick_game(GameFilter(), r).id for r in [random.Random(3)] for _ in range(5)]  # type: ignore[union-attr]
    assert first == again
    rng = random.Random(11)
    counts = {gid: 0 for gid in "abcd"}
    for _ in range(2000):
        counts[db.pick_game(GameFilter(), rng).id] += 1  # type: ignore[union-attr]
    assert all(400 < n < 600 for n in counts.values()), counts


def test_pick_counts_a_group_once_however_many_versions_it_has(db: Database) -> None:
    add(db, "single", "Solo Quest")
    for i in range(5):
        add(db, f"v{i}", "Many Versions")
    db.set_grouping([("single", "", 0, "single")] + [("many", f"v{i}", i, f"v{i}") for i in range(5)])
    rng = random.Random(5)
    got = [db.pick_game(GameFilter(), rng).title for _ in range(600)]  # type: ignore[union-attr]
    assert 220 < got.count("Many Versions") < 380, got.count("Many Versions")
    assert all(r.is_primary for r in (db.pick_game(GameFilter(), rng) for _ in range(50)) if r)  # type: ignore[misc]


def test_pick_on_a_device_needs_its_core_unlike_the_list(db: Database) -> None:
    add(db, "a", "Alpha")
    add(db, "g", "Gamma", "genesis")
    db.set_device_system("family-room", "snes", True, 1, T0)
    db.set_device_system("family-room", "genesis", False, 1, T0)  # on the device, but no core for it
    assert titles(db, present_on="family-room") == ["Alpha", "Gamma"]
    assert picks(db, GameFilter(present_on="family-room", launchable=True)) == {"a"}
    # Without a device there is nothing to be launchable on.
    assert picks(db, GameFilter(launchable=True)) == {"a", "g"}


def test_pick_with_nothing_matching_is_none(db: Database) -> None:
    rng = random.Random(1)
    assert db.pick_game(GameFilter(), rng) is None  # an empty catalog
    add(db, "a", "Alpha")
    assert db.pick_game(GameFilter(q="zzz"), rng) is None
    assert db.pick_game(GameFilter(system="genesis"), rng) is None
    assert db.pick_game(GameFilter(favorites=True), rng) is None
    assert db.pick_game(GameFilter(present_on="office"), rng) is None
    db.pick_game(GameFilter(q='"'), rng)  # FTS syntax can't raise


# -- pinned: the ribbon's systems (spec 7.1) ---------------------------------------------------------------


def test_pinned_limits_the_list_and_its_total_to_the_ribbon(db: Database) -> None:
    add(db, "a", "Alpha")
    add(db, "g", "Gamma", "genesis")
    add(db, "o", "Omega", device="office")
    assert titles(db, pinned=True, ribbon=("snes",)) == ["Alpha", "Omega"]
    assert db.query_games(GameFilter(pinned=True, ribbon=("snes",)), offset=0, limit=1)[1] == 2
    assert titles(db, pinned=True, ribbon=("genesis", "snes")) == ["Alpha", "Gamma", "Omega"]
    assert titles(db, pinned=True, ribbon=("SNES",)) == []  # the catalog lower-cases the ids; the match is on lower()
    assert titles(db, pinned=True, ribbon=("nes",)) == []  # configured, but nothing on it
    assert titles(db, ribbon=("snes",)) == ["Alpha", "Gamma", "Omega"]  # not asked for: the whole library
    assert titles(db, pinned=True) == ["Alpha", "Gamma", "Omega"]  # no ribbon: every system is pinned


def test_pinned_combines_with_the_other_filters_and_the_pick_honors_it(db: Database) -> None:
    add(db, "a", "Alpha")
    add(db, "o", "Omega", device="office")
    add(db, "g", "Gamma", "genesis")
    db.set_favorite("g", True, T0)
    ribbon = ("snes",)
    assert titles(db, pinned=True, ribbon=ribbon, present_on="office") == ["Omega"]
    assert titles(db, pinned=True, ribbon=ribbon, q="gam") == []  # search and the ribbon are one narrowing, if asked
    assert titles(db, pinned=True, ribbon=ribbon, favorites=True) == []
    assert titles(db, pinned=False, ribbon=ribbon, favorites=True) == ["Gamma"]  # Favorites cover the library
    db.upsert_game("m", "snes", "Missing", T0)  # on no device
    assert titles(db, pinned=True, ribbon=ribbon) == ["Alpha", "Omega"]
    assert titles(db, pinned=True, ribbon=ribbon, include_unavailable=True) == ["Alpha", "Missing", "Omega"]
    assert picks(db, GameFilter(pinned=True, ribbon=ribbon)) == {"a", "o"}
    assert picks(db, GameFilter(ribbon=ribbon)) == {"a", "o", "g"}


def test_an_upload_row_is_never_replaced_by_an_automatic_write(db: Database) -> None:
    add(db, "g1", "Alpha")
    assert db.set_art("g1", "zaparoo", "ab/g1.png", "image/png", "found", T0, None)
    db.set_upload("g1", "ab/g1.webp", "image/webp", T1)
    upload = db.art("g1")
    assert upload is not None and (upload.source, upload.file, upload.status) == ("upload", "ab/g1.webp", "found")
    assert not db.set_art("g1", "libretro", "ab/g1.png", "image/png", "found", T2, None)
    assert not db.set_art("g1", "none", None, None, "none", T2, T2)
    assert db.art("g1") == upload
    assert db.delete_upload("g1") == upload and db.art("g1") is None
    assert db.delete_upload("g1") is None
    assert db.set_art("g1", "zaparoo", "ab/g1.png", "image/png", "found", T2, None)  # automatic again
    assert db.delete_upload("g1") is None  # never deletes an automatic row


def test_group_uploads_come_primary_first_then_in_the_sheets_order(db: Database) -> None:
    for gid in ("p", "b", "c", "solo"):
        add(db, gid, "Same Game")
    db.set_grouping([("grp", "USA", 0, "p"), ("grp", "Japan", 2, "b"), ("grp", "Europe", 1, "c")])
    db.set_upload("b", "b.png", "image/png", T0)
    db.set_upload("c", "c.png", "image/png", T0)
    db.set_upload("solo", "solo.png", "image/png", T0)
    assert [(k, a.game_id) for k, a in db.group_uploads(["grp"])] == [("grp", "c"), ("grp", "b")]
    cover = db.cover_upload("p")
    assert cover is not None and cover.game_id == "c"  # the first offered member's, in the sheet's order
    db.set_upload("p", "p.png", "image/png", T1)
    assert [a.game_id for _, a in db.group_uploads(["grp", "solo"])] == ["p", "c", "b", "solo"]
    for gid in ("p", "b", "c", "solo"):  # its own always wins
        own = db.cover_upload(gid)
        assert own is not None and own.game_id == gid
    assert db.cover_upload("missing") is None
    first, again = db.art("p"), db.art("p")
    assert first is not None and again is not None and first.version == again.version
    db.set_upload("p", "p.png", "image/png", T2)
    later = db.art("p")
    assert later is not None and later.version != first.version and len(later.version) == 8


# -- played: a session on any device (spec 7.1, 10) --------------------------------------------------------


def session(device: str, game: str | None, started: str = "2026-11-05T19:00:00Z", name: str = "x") -> HistoryRow:
    return HistoryRow(device, started, game, "snes", name, 600, None, started)


@pytest.fixture
def played_db(db: Database) -> Database:
    """snes: Alpha (played), Beta, Omega (office only, starred); Zeta has two versions, only the second was played."""
    add(db, "a", "Alpha")
    add(db, "b", "Beta")
    add(db, "o", "Omega", device="office")
    add(db, "g", "Gamma", "genesis")
    add(db, "z1", "Zeta")
    add(db, "z2", "Zeta")
    db.set_grouping([("z", "USA", 0, "z1"), ("z", "Europe", 1, "z2")])
    db.set_favorite("b", True, T0)
    db.set_favorite("z1", True, T0)
    db.upsert_history(
        "family-room", [session("family-room", "a"), session("family-room", "z2", "2026-11-06T19:00:00Z")], T1
    )
    db.upsert_history("office", [session("office", "o")], T1)
    db.upsert_history("office", [session("office", None, "2026-11-07T01:00:00Z", "Homebrew")], T1)  # matches no game
    return db


def test_played_yes_and_no_partition_the_tiles_of_a_system(played_db: Database) -> None:
    everything = titles(played_db, system="snes")
    played = titles(played_db, system="snes", played=True)
    never = titles(played_db, system="snes", played=False)
    assert played == ["Alpha", "Omega", "Zeta"] and never == ["Beta"]
    assert sorted(played + never) == everything == ["Alpha", "Beta", "Omega", "Zeta"]
    assert titles(played_db, played=False) == ["Beta", "Gamma"]  # the whole library, a session on any device counts
    assert titles(played_db) == sorted([*everything, "Gamma"])  # left out: no filter


def test_played_counts_a_tile_played_when_any_version_was(played_db: Database) -> None:
    rows, total = played_db.query_games(GameFilter(played=True), offset=0, limit=100)
    zeta = next(r for r in rows if r.title == "Zeta")
    assert zeta.id == "z1" and total == 3  # the tile is the primary, which was never played itself
    assert "Zeta" not in titles(played_db, played=False)
    assert "Homebrew" not in titles(played_db, played=True)  # a session that matches no game counts for nothing


def test_played_combines_with_the_other_filters(played_db: Database) -> None:
    assert titles(played_db, played=True, favorites=True) == [
        "Zeta"
    ]  # starred through one version, played through another
    assert titles(played_db, played=False, favorites=True) == ["Beta"]
    assert titles(played_db, played=True, q="alp") == ["Alpha"]
    assert titles(played_db, played=False, q="alp") == []
    assert titles(played_db, played=True, present_on="office") == ["Omega"]
    assert titles(played_db, played=False, present_on="office") == []
    assert titles(played_db, played=False, present_on="family-room", system="snes") == ["Beta"]
    played_db.upsert_game("m", "snes", "Missing", T0)  # on no device
    assert titles(played_db, played=False) == ["Beta", "Gamma"]
    assert titles(played_db, played=False, include_unavailable=True) == ["Beta", "Gamma", "Missing"]
    assert titles(played_db, played=False, pinned=True, ribbon=("genesis",)) == ["Gamma"]


def test_played_totals_and_paging_count_tiles(played_db: Database) -> None:
    f = GameFilter(system="snes", played=True)
    rows, total = played_db.query_games(f, offset=0, limit=2)
    assert [r.title for r in rows] == ["Alpha", "Omega"] and total == 3
    rows, total = played_db.query_games(f, offset=2, limit=2)
    assert [r.title for r in rows] == ["Zeta"] and total == 3
    rows, total = played_db.query_games(GameFilter(system="snes", played=False), offset=1, limit=2)
    assert rows == [] and total == 1


def test_the_pick_honors_played(played_db: Database) -> None:
    assert picks(played_db, GameFilter(played=True)) == {"a", "o", "z1"}
    assert picks(played_db, GameFilter(played=False)) == {"b", "g"}
    assert picks(played_db, GameFilter(played=False, favorites=True)) == {"b"}
    assert played_db.pick_game(GameFilter(played=False, system="genesis", favorites=True), random.Random(1)) is None


# -- settings chosen in the browser (spec 6.3) -------------------------------------------------------------------


def test_a_setting_is_stored_read_replaced_and_deleted(db: Database) -> None:
    assert db.get_setting("ribbon") is None and not db.has_setting("ribbon")
    db.set_setting("ribbon", ["SNES", "Genesis"], T0)
    assert db.get_setting("ribbon") == ["SNES", "Genesis"] and db.has_setting("ribbon")  # order is kept
    db.set_setting("ribbon", ["Genesis"], T1)
    assert db.get_setting("ribbon") == ["Genesis"]
    row = db._conn.execute("SELECT key, value, changed_at FROM settings").fetchall()
    assert [tuple(r) for r in row] == [("ribbon", '["Genesis"]', T1)]  # replaced, not added, and the change is stamped
    db.set_setting("ribbon", [], T2)
    assert db.get_setting("ribbon") == [] and db.has_setting("ribbon")  # an empty list is a value, not "none stored"
    assert db.delete_setting("ribbon") is True
    assert db.get_setting("ribbon") is None and db.delete_setting("ribbon") is False


def test_settings_are_independent_and_a_bad_value_reads_as_none(db: Database) -> None:
    db.set_setting("a", {"x": 1}, T0)
    db.set_setting("b", "text", T0)
    assert (db.get_setting("a"), db.get_setting("b")) == ({"x": 1}, "text")
    db._conn.execute("UPDATE settings SET value = '{not json' WHERE key = 'a'")
    assert db.get_setting("a") is None and db.has_setting("a")
    assert db.delete_setting("a") and db.get_setting("b") == "text"
