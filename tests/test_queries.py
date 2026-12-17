import pytest

from cartridge.catalog import Availability, Catalog, GamePage
from cartridge.db import Database, GameFilter
from cartridge.events import EventHub
from cartridge.ids import game_id
from cartridge.registry import DeviceRegistry
from cartridge.sim.harness import Simulation

pytestmark = pytest.mark.anyio

GUNSTAR = game_id("Genesis", "Gunstar Heroes (USA).md")
FAMILY_ONLY = game_id("NES", "Family Only Quest (USA).nes")


@pytest.fixture
async def cat(sim: Simulation, db: Database, registry: DeviceRegistry) -> Catalog:
    c = Catalog(db, registry, EventHub())
    await c.sync("family-room")
    await c.sync("office")
    return c


def query(
    cat: Catalog,
    *,
    system: str | None = None,
    q: str | None = None,
    device: str | None = None,
    only_device: bool = False,
    favorites: bool = False,
    show_unavailable: bool = False,
    offset: int = 0,
    limit: int = 100,
) -> GamePage:
    f = GameFilter(
        system=system,
        q=q,
        present_on=device if only_device else None,
        favorites=favorites,
        include_unavailable=show_unavailable,
    )
    return cat.games(f, device=device, offset=offset, limit=limit)


def titles(page: GamePage) -> list[str]:
    return [i.title for i in page.items]


async def test_only_device_excludes_other_devices_games(cat: Catalog) -> None:
    assert "Family Only Quest" in titles(query(cat))
    office_titles = titles(query(cat, device="office", only_device=True))
    assert "Family Only Quest" not in office_titles and "Contra" in office_titles


async def test_availability_per_device(cat: Catalog) -> None:
    items = {i.title: i for i in query(cat).items}
    assert items["Gunstar Heroes"].availability == {
        "family-room": Availability(True, None),
        "office": Availability(False, "core_missing"),
    }
    assert items["Family Only Quest"].availability["office"] == Availability(False, "not_on_device")
    assert items["Family Only Quest"].availability["family-room"] == Availability(True, None)
    assert items["Gunstar Heroes"].system_name == "Genesis"
    assert cat.game(GUNSTAR) == items["Gunstar Heroes"]


async def test_unknown_game_and_device(cat: Catalog) -> None:
    assert cat.game("nope") is None
    with pytest.raises(KeyError):
        query(cat, device="nope", only_device=True)


async def test_paging_and_search(cat: Catalog) -> None:
    page = query(cat, limit=2)
    assert len(page.items) == 2 and page.total == 7
    assert titles(query(cat, q="gunstar")) == ["Gunstar Heroes"]
    assert titles(query(cat, system="NES")) == ["Contra", "Family Only Quest"]


async def test_systems_only_with_present_games(cat: Catalog) -> None:
    systems = {s.id: s for s in cat.systems()}
    assert set(systems) == {"SNES", "Genesis", "NES"}
    assert systems["Genesis"].name == "Genesis" and systems["Genesis"].game_count == 2


async def test_favorites(cat: Catalog) -> None:
    assert cat.set_favorite("nope", True) is False
    assert cat.set_favorite(GUNSTAR, True) is True
    assert titles(query(cat, favorites=True)) == ["Gunstar Heroes"]
    game = cat.game(GUNSTAR)
    assert game is not None and game.favorite is True
    assert cat.set_favorite(GUNSTAR, False) is True
    assert titles(query(cat, favorites=True)) == []


async def test_last_launched_reads_newest_ok(cat: Catalog, db: Database) -> None:
    assert cat.last_launched("office") is None
    db.record_launch("office", FAMILY_ONLY, "2026-11-01T10:00:00+00:00", "ok", None)
    db.record_launch("office", GUNSTAR, "2026-11-02T10:00:00+00:00", "ok", None)
    db.record_launch("office", FAMILY_ONLY, "2026-11-03T10:00:00+00:00", "failed", "boom")
    last = cat.last_launched("office")
    assert last is not None and last.game_id == GUNSTAR
    assert last.title == "Gunstar Heroes" and last.at == "2026-11-02T10:00:00+00:00"


async def test_sync_state(cat: Catalog, registry: DeviceRegistry) -> None:
    state = cat.sync_state("office")
    assert state is not None and not state.running and state.status == "ok"
    assert state.finished_at and state.last_good_at == state.finished_at and state.error is None
    assert state.seen == 6
    assert Catalog(Database.memory(), registry, EventHub()).sync_state("office") is None


# -- the ribbon (spec 7.1) --------------------------------------------------------------------------------------


async def test_systems_list_the_pinned_first_in_the_ribbon_order(cat: Catalog) -> None:
    plain = cat.systems()
    assert [s.id for s in plain] == ["Genesis", "NES", "SNES"] and all(s.pinned for s in plain)  # nothing configured
    cat.ribbon = ("snes", "psx", "genesis")  # an id no device reports is simply left off
    listed = cat.systems()
    assert [(s.id, s.pinned) for s in listed] == [("SNES", True), ("Genesis", True), ("NES", False)]
    assert listed[0].game_count == 3 and listed[0].name == "Super Nintendo"


async def test_catalog_lower_cases_the_ribbon_it_is_given(
    sim: Simulation, db: Database, registry: DeviceRegistry
) -> None:
    c = Catalog(db, registry, EventHub(), ribbon=["SNES", "Genesis"])
    assert c.ribbon == ("snes", "genesis")


async def test_pinned_lists_only_ribbon_systems_and_leaves_the_rest_findable(cat: Catalog) -> None:
    everything = titles(query(cat))
    pinned = GameFilter(pinned=True)
    assert titles(cat.games(pinned, device=None, offset=0, limit=100)) == everything  # nothing configured
    cat.ribbon = ("snes", "genesis")
    page = cat.games(pinned, device=None, offset=0, limit=100)
    assert page.total == len(page.items) < len(everything)
    assert {i.system_id for i in page.items} == {"SNES", "Genesis"}
    assert "Family Only Quest" not in titles(page) and "Family Only Quest" in titles(query(cat, q="family only"))
    # pinned follows the device narrowing and show_unavailable like the other filters
    office = GameFilter(pinned=True, present_on="office")
    assert {i.system_id for i in cat.games(office, device="office", offset=0, limit=100).items} <= {"SNES", "Genesis"}
    assert cat.games(GameFilter(pinned=True, system="NES"), device=None, offset=0, limit=100).items == []
    assert cat.pick(GameFilter(pinned=True, system="NES"), device=None) is None
    for _ in range(40):
        picked = cat.pick(pinned, device=None)
        assert picked is not None and picked.system_id in {"SNES", "Genesis"}


# -- the ribbon chosen in the browser (spec 6.3, 10) -------------------------------------------------------------


async def test_a_stored_ribbon_beats_the_configured_one_and_reset_falls_back(
    sim: Simulation, db: Database, registry: DeviceRegistry
) -> None:
    c = Catalog(db, registry, EventHub(), ribbon=["Genesis"])
    await c.sync("family-room")
    await c.sync("office")
    assert (c.ribbon, c.ribbon_stored) == (("genesis",), False)
    c.set_ribbon(["SNES", "NES"])
    assert (c.ribbon, c.ribbon_stored) == (("snes", "nes"), True)  # at once, in the order given
    assert [(s.id, s.pinned) for s in c.systems()] == [("SNES", True), ("NES", True), ("Genesis", False)]
    assert {i.system_id for i in c.games(GameFilter(pinned=True), device=None, offset=0, limit=100).items} == {
        "SNES",
        "NES",
    }
    assert Catalog(db, registry, EventHub(), ribbon=["Genesis"]).ribbon == ("snes", "nes")  # it survives a restart
    c.set_ribbon([])  # stored, and it means every system: the configured Genesis is not used
    assert (c.ribbon, c.ribbon_stored) == ((), True) and all(s.pinned for s in c.systems())
    assert c.reset_ribbon() is True
    assert (c.ribbon, c.ribbon_stored) == (("genesis",), False)
    assert [(s.id, s.pinned) for s in c.systems()] == [("Genesis", True), ("NES", False), ("SNES", False)]
    assert c.reset_ribbon() is False  # nothing stored any more


async def test_a_stored_id_whose_system_has_gone_is_skipped(cat: Catalog, db: Database) -> None:
    cat.set_ribbon(["SNES", "Saturn"])  # no device reports Saturn (any more)
    assert [(s.id, s.pinned) for s in cat.systems()] == [("SNES", True), ("Genesis", False), ("NES", False)]
    page = cat.games(GameFilter(pinned=True), device=None, offset=0, limit=100)
    assert {i.system_id for i in page.items} == {"SNES"}


async def test_a_stored_value_that_is_not_a_list_of_text_counts_as_none(
    sim: Simulation, db: Database, registry: DeviceRegistry
) -> None:
    db.set_setting("ribbon", {"systems": ["SNES"]}, "t")
    assert Catalog(db, registry, EventHub(), ribbon=["Genesis"]).ribbon == ("genesis",)
    db.set_setting("ribbon", ["SNES", 3], "t")
    c = Catalog(db, registry, EventHub(), ribbon=["Genesis"])
    assert (c.ribbon, c.ribbon_stored) == (("genesis",), False)


async def test_system_ids_are_those_with_games_as_the_catalog_spells_them(cat: Catalog) -> None:
    assert cat.system_ids() == {"genesis": "Genesis", "nes": "NES", "snes": "SNES"}


async def test_announcing_the_ribbon_sends_one_event_with_no_data(
    sim: Simulation, db: Database, registry: DeviceRegistry
) -> None:
    hub = EventHub()
    c = Catalog(db, registry, hub)
    async with hub.subscribe("lan") as events:
        c.announce_ribbon()
        assert await anext(events) == {"type": "ribbon"}
