import asyncio

import pytest

from cartridge import catalog as catalog_module
from cartridge.catalog import Catalog
from cartridge.db import Database, HistoryRow
from cartridge.events import EventHub
from cartridge.ids import game_id
from cartridge.registry import DeviceRegistry
from cartridge.sim.fake_zaparoo import FakeZaparoo
from cartridge.sim.harness import Simulation
from tests.conftest import family, office

pytestmark = pytest.mark.anyio

SONIC = game_id("Genesis", "Sonic the Hedgehog (USA, Europe).md")


async def synced(db: Database, registry: DeviceRegistry) -> Catalog:
    cat = Catalog(db, registry, EventHub())
    await cat.sync("family-room")
    await cat.sync("office")
    return cat


async def playing_on(registry: DeviceRegistry, device: str) -> None:
    for _ in range(500):
        if registry.status(device).now_playing is not None:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("now playing never arrived")


async def test_ingest_maps_known_paths_and_keeps_unresolved(
    sim: Simulation, db: Database, registry: DeviceRegistry
) -> None:
    cat = await synced(db, registry)
    fake = family(sim).fake
    # An NFC card: no mediaId, an empty mediaPath.
    fake.history.insert(
        0,
        {
            "systemId": "NES",
            "mediaName": "Card Game",
            "mediaPath": "",
            "startedAt": "2026-11-06T09:00:00+00:00",
            "playTime": 5,
        },
    )
    fake.history.insert(
        0,
        {
            "systemId": "SNES",
            "mediaName": "Homebrew",
            "mediaPath": "/media/fat/games/SNES/Homebrew.sfc",
            "startedAt": "2026-11-06T10:00:00+00:00",
            "playTime": 7,
        },
    )
    await cat.ingest_history("family-room")
    rows = {r.media_name: r for r in db.recent_history(50) if r.device == "family-room"}
    assert rows["Sonic the Hedgehog"].game_id == SONIC
    assert rows["Super Metroid"].game_id is not None
    assert rows["Homebrew"].game_id is None
    assert rows["Card Game"].game_id is None and rows["Card Game"].system_id == "NES"
    assert all(r.ingested_at for r in rows.values())


async def test_recent_merges_devices_newest_first(sim: Simulation, db: Database, registry: DeviceRegistry) -> None:
    cat = await synced(db, registry)
    await cat.ingest_history("family-room")
    await cat.ingest_history("office")
    items = cat.recent()
    assert [i.title for i in items] == ["Contra", "Super Metroid", "Sonic the Hedgehog"]
    assert [i.device for i in items] == ["office", "family-room", "family-room"]
    assert all(i.as_of is None for i in items)
    assert cat.recent(limit=1)[0].title == "Contra"


async def test_recent_keeps_offline_device_with_as_of(sim: Simulation, db: Database, registry: DeviceRegistry) -> None:
    cat = await synced(db, registry)
    await cat.ingest_history("office")
    await cat.ingest_history("family-room")
    stamp = db.history_as_of("office")
    office(sim).fake.refuse = True
    for _ in range(500):
        if not registry.status("office").online:
            break
        await asyncio.sleep(0.01)
    assert not registry.status("office").online
    await cat.ingest_history("office")  # offline: logged, not raised
    items = {i.device: i for i in cat.recent()}
    assert items["office"].title == "Contra" and items["office"].as_of == stamp
    assert items["family-room"].as_of is None


async def test_ingest_unknown_device_raises(db: Database, registry: DeviceRegistry) -> None:
    with pytest.raises(KeyError):
        await Catalog(db, registry, EventHub()).ingest_history("nope")


async def test_now_playing_resolves_game(sim: Simulation, db: Database, registry: DeviceRegistry) -> None:
    cat = await synced(db, registry)
    assert cat.resolve_now_playing("family-room") is None
    media = next(m for m in family(sim).fake.media if m["name"] == "Super Metroid")
    await family(sim).fake.play(media["mediaId"])
    await playing_on(registry, "family-room")
    playing = cat.resolve_now_playing("family-room")
    assert playing is not None
    assert playing.game_id == game_id("SNES", "Super Metroid (USA).sfc")
    assert playing.title == "Super Metroid" and playing.system_id == "SNES"


async def test_now_playing_unindexed_path_keeps_media_name(
    sim: Simulation, db: Database, registry: DeviceRegistry
) -> None:
    cat = await synced(db, registry)
    fake = family(sim).fake
    fake.media.append(
        {**fake.media[0], "mediaId": 999, "name": "Homebrew", "path": "/media/fat/games/SNES/Homebrew.sfc"}
    )
    await fake.play(999)
    await playing_on(registry, "family-room")
    playing = cat.resolve_now_playing("family-room")
    assert playing is not None and playing.game_id is None and playing.title == "Homebrew"


async def test_now_playing_unknown_device(db: Database, registry: DeviceRegistry) -> None:
    with pytest.raises(KeyError):
        Catalog(db, registry, EventHub()).resolve_now_playing("nope")


# -- every session (spec 7.2): paged, stored once, updated when a running session ends ------------------


def sessions(db: Database, device: str = "family-room") -> list[HistoryRow]:
    return [r for r in db.recent_history(500) if r.device == device]


def history_calls(fake: FakeZaparoo) -> list[dict[str, object]]:
    return [p for method, p in fake.received if method == "media.history"]


async def test_every_session_of_a_game_is_stored(sim: Simulation, db: Database, registry: DeviceRegistry) -> None:
    cat = await synced(db, registry)
    await cat.ingest_history("family-room")
    rows = sessions(db)
    assert len(rows) == 4  # Super Metroid once, Sonic three times
    sonic = [r for r in rows if r.game_id == SONIC]
    assert [r.play_time for r in sonic] == [600, 1500, 300]
    assert all(r.ended_at for r in rows)
    assert all("distinctMedia" not in p for p in history_calls(family(sim).fake))


async def test_a_second_ingest_adds_nothing_and_stops_after_the_first_page(
    sim: Simulation, db: Database, registry: DeviceRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(catalog_module, "HISTORY_LIMIT", 2)
    cat = await synced(db, registry)
    fake = family(sim).fake
    await cat.ingest_history("family-room")
    assert len(history_calls(fake)) == 2  # four sessions, two to a page
    before = sessions(db)
    fake.received.clear()
    await cat.ingest_history("family-room")
    assert len(history_calls(fake)) == 1  # the first page was all stored: nothing older is asked for
    assert [(r.started_at, r.play_time) for r in sessions(db)] == [(r.started_at, r.play_time) for r in before]


async def test_paging_goes_on_until_a_page_is_all_stored(
    sim: Simulation, db: Database, registry: DeviceRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(catalog_module, "HISTORY_LIMIT", 2)
    cat = await synced(db, registry)
    fake = family(sim).fake
    await cat.ingest_history("family-room")
    fake.history.insert(
        0, {**fake.history[0], "startedAt": "2026-11-06T08:00:00+00:00", "endedAt": "2026-11-06T08:10:00+00:00"}
    )
    fake.received.clear()
    await cat.ingest_history("family-room")
    assert len(sessions(db)) == 5
    assert len(history_calls(fake)) == 2  # the new page, then one all stored


async def test_the_page_cap_bounds_one_ingest(
    sim: Simulation, db: Database, registry: DeviceRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(catalog_module, "HISTORY_LIMIT", 1)
    monkeypatch.setattr(catalog_module, "HISTORY_PAGES", 2)
    cat = await synced(db, registry)
    await cat.ingest_history("family-room")
    assert len(history_calls(family(sim).fake)) == 2
    assert len(sessions(db)) == 2
    await cat.ingest_history("family-room")  # the newest are stored: it does not reach for older ones
    assert len(sessions(db)) == 2


async def test_a_running_session_is_updated_and_never_counted_twice(
    sim: Simulation, db: Database, registry: DeviceRegistry
) -> None:
    cat = await synced(db, registry)
    fake = family(sim).fake
    started = "2026-11-06T09:00:00+00:00"
    running = {**fake.history[0], "startedAt": started, "playTime": 0}
    del running["endedAt"]
    fake.history.insert(0, running)
    await cat.ingest_history("family-room")
    (row,) = [r for r in sessions(db) if r.started_at == started]
    assert (row.ended_at, row.play_time) == (None, 0)
    totals = db.play_totals(None)

    running.update(endedAt="2026-11-06T09:01:30+00:00", playTime=90)
    await cat.ingest_history("family-room")
    (row,) = [r for r in sessions(db) if r.started_at == started]
    assert (row.ended_at, row.play_time) == ("2026-11-06T09:01:30+00:00", 90)
    assert len(sessions(db)) == 5
    after = db.play_totals(None)
    assert (after.sessions, after.seconds) == (totals.sessions, totals.seconds + 90)


async def test_a_session_cached_before_the_migration_gets_its_end_time(
    sim: Simulation, db: Database, registry: DeviceRegistry
) -> None:
    cat = await synced(db, registry)
    legacy = HistoryRow("family-room", "2026-11-04T20:00:00+00:00", SONIC, "Genesis", "Sonic the Hedgehog", 600, None)
    db.upsert_history("family-room", [legacy], "2026-11-05T00:00:00")
    await cat.ingest_history("family-room")
    rows = {r.started_at: r for r in sessions(db)}
    assert rows[legacy.started_at].ended_at == "2026-11-04T20:10:00+00:00"
    assert len(rows) == 4


async def test_recent_shows_a_game_once_however_often_it_was_played(
    sim: Simulation, db: Database, registry: DeviceRegistry
) -> None:
    cat = await synced(db, registry)
    await cat.ingest_history("family-room")
    titles = [i.title for i in cat.recent()]
    assert titles == ["Super Metroid", "Sonic the Hedgehog"]
