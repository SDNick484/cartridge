"""Versions of a game through sync and the catalog queries (spec 6.2, 6.3, 7.1): one tile per group."""

import sqlite3

import pytest

from cartridge.catalog import Availability, Catalog, GameItem, GamePage
from cartridge.db import _MIGRATIONS, Database, GameFilter
from cartridge.events import EventHub
from cartridge.ids import game_id
from cartridge.registry import DeviceRegistry
from cartridge.sim.harness import SimDevice, Simulation

pytestmark = pytest.mark.anyio

METROID_USA = game_id("SNES", "Super Metroid (USA).sfc")
METROID_EUR = game_id("SNES", "Super Metroid (Europe).sfc")
RAIDEN_MAIN = game_id("Arcade", "Raiden II (US, set 1).mra")
RAIDEN_ALT_COPY = game_id("Arcade", "_alternatives/_Raiden II/Raiden II (US, set 1).mra")
DISC_1 = game_id("PSX", "NAS/Chrono Cross (USA) (Disc 1).chd")
DISC_2 = game_id("PSX", "NAS/Chrono Cross (USA) (Disc 2).chd")
AERO = game_id("Genesis", "NAS/Aero the Acro-Bat (USA).zip/Aero the Acro-Bat (USA).md")
AERO_DOUBLED = game_id("Genesis", "NAS/genesis/Aero the Acro-Bat (USA).zip/Aero the Acro-Bat (USA).md")


@pytest.fixture
async def sim(sim: Simulation) -> Simulation:
    """family-room and office, plus versions-shelf: arcade alternates, a two-disc game and a doubled folder."""
    await sim.add("versions_shelf")
    return sim


def shelf(sim: Simulation) -> SimDevice:
    return sim.devices[2]


@pytest.fixture
async def cat(sim: Simulation, db: Database, registry: DeviceRegistry) -> Catalog:
    c = Catalog(db, registry, EventHub())
    for name in registry.names():
        assert (await c.sync(name)).status == "ok"
    return c


def query(cat: Catalog, **kw: object) -> GamePage:
    args: dict[str, object] = {"system": None, "q": None, "favorites": False, "show_unavailable": False}
    args.update(kw)
    device = args.pop("device", None)
    only_device = args.pop("only_device", False)
    paging = {"offset": args.pop("offset", 0), "limit": args.pop("limit", 100)}
    f = GameFilter(
        system=args["system"],  # type: ignore[arg-type]
        q=args["q"],  # type: ignore[arg-type]
        present_on=device if only_device else None,  # type: ignore[arg-type]
        favorites=bool(args["favorites"]),
        include_unavailable=bool(args["show_unavailable"]),
    )
    return cat.games(f, device=device, **paging)  # type: ignore[arg-type]


def one(cat: Catalog, q: str) -> GameItem:
    page = query(cat, q=q)
    assert page.total == 1 and len(page.items) == 1, [i.title for i in page.items]
    return page.items[0]


async def test_counts_and_paging_are_by_group(cat: Catalog, sim: Simulation) -> None:
    on_shelf = query(cat, device="versions-shelf", only_device=True)
    assert len(shelf(sim).fake.media) == 8
    assert on_shelf.total == 3 and sorted(i.title for i in on_shelf.items) == [
        "Aero the Acro-Bat",
        "Chrono Cross",
        "Raiden II",
    ]
    everything = query(cat)
    paged = [query(cat, offset=n, limit=1) for n in range(everything.total)]
    assert all(p.total == everything.total and len(p.items) == 1 for p in paged)
    assert [p.items[0].id for p in paged] == [i.id for i in everything.items]
    assert len({i.title for i in everything.items}) == everything.total  # every title once
    counts = {s.id: s.game_count for s in cat.systems()}
    assert counts["Arcade"] == 1 and counts["PSX"] == 1 and counts["SNES"] == 3


async def test_search_returns_a_group_once_with_its_versions(cat: Catalog) -> None:
    raiden = one(cat, "raiden")
    assert raiden.id == RAIDEN_MAIN
    assert [v.label for v in raiden.variants] == ["US, set 1", "Europe 000620", "Japan"]
    assert RAIDEN_ALT_COPY not in [v.id for v in raiden.variants]  # the same set again collapses
    chrono = one(cat, "chrono")
    assert chrono.id == DISC_1 and [(v.id, v.label) for v in chrono.variants] == [
        (DISC_1, "Disc 1"),
        (DISC_2, "Disc 2"),
    ]
    aero = one(cat, "aero")
    assert aero.id == AERO and [v.id for v in aero.variants] == [AERO]


async def test_tile_availability_is_the_union_and_each_version_has_its_own(cat: Catalog) -> None:
    metroid = one(cat, "metroid")
    assert metroid.id == METROID_USA and [v.label for v in metroid.variants] == ["USA", "Europe"]
    europe = metroid.variants[1]
    assert europe.id == METROID_EUR
    assert europe.availability["office"] == Availability(False, "not_on_device")
    assert europe.availability["family-room"] == Availability(True, None)
    assert metroid.availability["office"] == Availability(True, None)
    assert metroid.availability["versions-shelf"] == Availability(False, "not_on_device")
    office_only = query(cat, device="office", only_device=True, q="metroid")
    assert [i.id for i in office_only.items] == [METROID_USA]


async def test_any_member_finds_its_group(cat: Catalog) -> None:
    for gid in (METROID_EUR, METROID_USA):
        item = cat.game(gid)
        assert item is not None and item.id == METROID_USA and len(item.variants) == 2
    doubled = cat.game(AERO_DOUBLED)  # not offered, but still the same game
    assert doubled is not None and doubled.id == AERO


async def test_favorites_are_per_member_and_any_marks_the_tile(cat: Catalog) -> None:
    assert cat.set_favorite(METROID_EUR, True)
    metroid = one(cat, "metroid")
    assert metroid.favorite and [v.favorite for v in metroid.variants] == [False, True]
    assert [i.id for i in query(cat, favorites=True).items] == [METROID_USA]
    assert cat.set_favorite(DISC_2, True)
    assert [i.id for i in query(cat, favorites=True).items] == [DISC_1, METROID_USA]


async def test_resync_keeps_the_same_primary(cat: Catalog, sim: Simulation, db: Database) -> None:
    before = [(i.id, [(v.id, v.label) for v in i.variants]) for i in query(cat).items]
    fake = shelf(sim).fake
    fake.media.reverse()
    fake.reindex()  # new media ids, other order: the same files
    assert (await cat.sync("versions-shelf")).status == "ok"
    assert [(i.id, [(v.id, v.label) for v in i.variants]) for i in query(cat).items] == before
    with db.transaction():
        assert cat.regroup() == 0  # nothing left to move


async def test_primary_moves_when_it_is_gone_everywhere(cat: Catalog, sim: Simulation) -> None:
    fake = shelf(sim).fake
    fake.media[:] = [m for m in fake.media if m["relativePath"] != "Arcade/Raiden II (US, set 1).mra"]
    fake.reindex()
    assert (await cat.sync("versions-shelf")).status == "ok"
    raiden = one(cat, "raiden")
    assert raiden.id == RAIDEN_ALT_COPY  # the copy under _alternatives is now the one left
    assert [v.label for v in raiden.variants] == ["US, set 1", "Europe 000620", "Japan"]
    unavailable = query(cat, q="raiden", show_unavailable=True)
    assert [i.id for i in unavailable.items] == [RAIDEN_ALT_COPY]  # still one tile


async def test_a_database_from_before_grouping_is_grouped_on_start(registry: DeviceRegistry) -> None:
    conn = sqlite3.connect(":memory:", isolation_level=None)
    conn.executescript(f"BEGIN;\n{_MIGRATIONS[0]}\nPRAGMA user_version = 1;\nCOMMIT;")
    conn.execute("INSERT INTO systems(id, name) VALUES ('SNES', 'Super Nintendo')")
    for gid, rel in ((METROID_USA, "Super Metroid (USA).sfc"), (METROID_EUR, "Super Metroid (Europe).sfc")):
        conn.execute(
            "INSERT INTO games(id, system_id, title, sort_title, first_seen, updated_at) "
            "VALUES (?, 'SNES', 'Super Metroid', 'super metroid', 't', 't')",
            (gid,),
        )
        conn.execute(
            "INSERT INTO device_media VALUES ('family-room', ?, 'r', ?, ?, 1, 't')", (gid, "/media/fat/" + rel, rel)
        )
    db = Database(conn)  # migrates: every game is a group of its own
    rows, total = db.query_games(GameFilter(), offset=0, limit=10)
    assert total == 2
    Catalog(db, registry, EventHub())
    rows, total = db.query_games(GameFilter(), offset=0, limit=10)
    assert total == 1 and rows[0].id == METROID_USA and rows[0].is_primary


async def test_pinned_counts_by_group(cat: Catalog, sim: Simulation) -> None:
    cat.ribbon = ("arcade",)
    pinned = cat.games(GameFilter(pinned=True), device=None, offset=0, limit=100)
    assert [i.title for i in pinned.items] == ["Raiden II"] and pinned.total == 1  # its copies are one tile
    assert {s.id: s.pinned for s in cat.systems()}["Arcade"] is True
    cat.ribbon = ("psx", "genesis")
    both = cat.games(GameFilter(pinned=True, present_on="versions-shelf"), device="versions-shelf", offset=0, limit=100)
    assert sorted(i.title for i in both.items) == ["Aero the Acro-Bat", "Chrono Cross"] and both.total == 2
