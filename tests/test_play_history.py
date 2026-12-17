"""One game's play history (spec 6.3, 10): the sums behind the launch sheet's "Your history" block.

Over a hand-built library (`metroid` is one tile of two versions, `zelda` a single game, `unplayed` never played) and
over the synced simulation, whose devices disagree about who has what.
"""

import asyncio

import pytest

from cartridge.catalog import Catalog
from cartridge.db import Database, HistoryRow
from cartridge.events import EventHub
from cartridge.ids import game_id
from cartridge.registry import DeviceRegistry
from cartridge.sim.harness import Simulation
from tests.conftest import family, office

T0 = "2026-11-01T00:00:00Z"
FR, OFFICE = "family-room", "office"


def session(device: str, started: str, play: int, game: str | None, ended: bool = True, name: str = "x") -> HistoryRow:
    return HistoryRow(device, started, game, "SNES", name, play, None, started if ended else None)


@pytest.fixture
def lib(db: Database) -> Database:
    db.upsert_system("SNES", "Super Nintendo", None, None)
    for gid, title in (
        ("metroid-usa", "Super Metroid"),
        ("metroid-eur", "Super Metroid"),
        ("zelda", "Zelda"),
        ("unplayed", "Unplayed"),
    ):
        db.upsert_game(gid, "SNES", title, T0)
    db.set_grouping(
        [
            ("metroid", "USA", 0, "metroid-usa"),
            ("metroid", "Europe", 1, "metroid-eur"),
            ("zelda", "", 0, "zelda"),
            ("unplayed", "", 0, "unplayed"),
        ]
    )
    return db


def test_a_game_never_played_has_no_sessions(lib: Database) -> None:
    assert lib.group_play("unplayed") == []
    assert lib.group_play("no-such-group") == []


def test_one_session(lib: Database) -> None:
    lib.upsert_history(FR, [session(FR, "2026-11-05T19:00:00Z", 2700, "zelda")], T0)
    (only,) = lib.group_play("zelda")
    assert (only.device, only.game_id, only.seconds, only.sessions) == (FR, "zelda", 2700, 1)
    assert only.first_started == only.last_started == "2026-11-05T19:00:00Z"


def test_sessions_on_two_devices_are_summed_per_device(lib: Database) -> None:
    lib.upsert_history(
        FR,
        [
            session(FR, "2026-11-05T19:00:00Z", 600, "zelda"),
            session(FR, "2026-11-07T19:00:00Z", 1200, "zelda"),
            session(FR, "2026-11-06T19:00:00Z", 50, "unplayed"),  # another game: not in this tile
        ],
        T0,
    )
    lib.upsert_history(OFFICE, [session(OFFICE, "2026-11-06T08:00:00Z", 300, "zelda")], T0)
    got = {g.device: g for g in lib.group_play("zelda")}
    assert (got[FR].seconds, got[FR].sessions) == (1800, 2)
    assert (got[FR].first_started, got[FR].last_started) == ("2026-11-05T19:00:00Z", "2026-11-07T19:00:00Z")
    assert (got[OFFICE].seconds, got[OFFICE].sessions) == (300, 1)
    assert len(got) == 2


def test_two_versions_of_a_tile_are_both_in_its_play(lib: Database) -> None:
    lib.upsert_history(FR, [session(FR, "2026-11-05T19:00:00Z", 600, "metroid-usa")], T0)
    lib.upsert_history(OFFICE, [session(OFFICE, "2026-11-06T19:00:00Z", 300, "metroid-eur")], T0)
    got = lib.group_play("metroid")
    assert sorted((g.game_id, g.seconds) for g in got) == [("metroid-eur", 300), ("metroid-usa", 600)]
    assert [s.device for s in lib.sessions_of_group("metroid", 5)] == [OFFICE, FR]  # newest first, across versions


def test_a_running_session_is_counted_once(lib: Database) -> None:
    start = "2026-11-05T19:00:00Z"
    lib.upsert_history(FR, [session(FR, start, 0, "zelda", ended=False)], T0)
    lib.upsert_history(FR, [session(FR, start, 90, "zelda", ended=False)], T0)
    (only,) = lib.group_play("zelda")
    assert (only.seconds, only.sessions) == (90, 1)


def test_a_session_nothing_matched_is_in_no_tile(lib: Database) -> None:
    lib.upsert_history(FR, [session(FR, "2026-11-05T19:00:00Z", 999, None, name="Zelda")], T0)
    assert lib.group_play("zelda") == [] and lib.group_play("unplayed") == []
    assert lib.sessions_of_group("zelda", 5) == []


# -- the catalog's block, over the simulation -----------------------------------------------------------

METROID_USA = game_id("SNES", "Super Metroid (USA).sfc")
METROID_EUR = game_id("SNES", "Super Metroid (Europe).sfc")
SONIC = game_id("Genesis", "Sonic the Hedgehog (USA, Europe).md")
CONTRA = game_id("NES", "Contra (USA).nes")
DONKEY = game_id("SNES", "Donkey Kong Country (USA).sfc")


async def synced_with_history(sim: Simulation, db: Database, registry: DeviceRegistry) -> Catalog:
    cat = Catalog(db, registry, EventHub())
    for name in (FR, OFFICE):
        await cat.sync(name)
    for name in (FR, OFFICE):
        await cat.ingest_history(name)
    return cat


@pytest.mark.anyio
async def test_the_block_for_a_game_played_on_one_device(
    sim: Simulation, db: Database, registry: DeviceRegistry
) -> None:
    cat = await synced_with_history(sim, db, registry)
    play = cat.play(SONIC)
    assert play is not None
    assert (play.sessions, play.total_seconds) == (3, 600 + 1500 + 300)
    assert play.last_played_at == "2026-11-04T20:00:00Z" or play.last_played_at.startswith("2026-11-04T20:00:00")
    assert play.first_played_at is not None and play.first_played_at.startswith("2026-10-30T20:00:00")
    assert play.last_device is not None and (play.last_device.name, play.last_device.label) == (FR, "Family Room")
    assert play.by_device == [] and play.by_version == []  # one device, one version: no breakdowns
    assert [(s.seconds, s.device.name) for s in play.recent] == [(600, FR), (1500, FR), (300, FR)]  # newest first
    assert play.playing_on is None and play.as_of is None


@pytest.mark.anyio
async def test_the_block_for_a_game_never_played(sim: Simulation, db: Database, registry: DeviceRegistry) -> None:
    cat = await synced_with_history(sim, db, registry)
    play = cat.play(DONKEY)
    assert play is not None
    assert (play.sessions, play.total_seconds) == (0, 0)
    assert play.last_played_at is None and play.last_device is None and play.first_played_at is None
    assert play.recent == [] and play.by_device == [] and play.by_version == []
    assert cat.play("not-a-game") is None


@pytest.mark.anyio
async def test_versions_and_devices_are_summed_with_their_split(
    sim: Simulation, db: Database, registry: DeviceRegistry
) -> None:
    cat = await synced_with_history(sim, db, registry)
    db.upsert_history(OFFICE, [session(OFFICE, "2026-11-08T10:00:00Z", 500, METROID_USA)], T0)
    db.upsert_history(FR, [session(FR, "2026-11-09T10:00:00Z", 300, METROID_EUR)], T0)
    for member in (METROID_USA, METROID_EUR):  # any version's id finds the tile, and the same numbers
        play = cat.play(member)
        assert play is not None
        assert (play.sessions, play.total_seconds) == (3, 2700 + 500 + 300)
        assert [(d.name, d.label, d.seconds) for d in play.by_device] == [
            (FR, "Family Room", 3000),
            (OFFICE, "Office", 500),
        ]
        assert play.by_device[1].last_played_at == "2026-11-08T10:00:00Z"
        assert [(v.label, v.seconds) for v in play.by_version] == [("USA", 3200), ("Europe", 300)]
        assert play.last_played_at == "2026-11-09T10:00:00Z"
        assert play.last_device is not None and play.last_device.name == FR
        assert [s.started_at for s in play.recent][:2] == ["2026-11-09T10:00:00Z", "2026-11-08T10:00:00Z"]


@pytest.mark.anyio
async def test_only_the_last_five_sessions_are_listed(sim: Simulation, db: Database, registry: DeviceRegistry) -> None:
    cat = await synced_with_history(sim, db, registry)
    db.upsert_history(
        FR, [session(FR, f"2026-11-1{d}T10:00:00Z", 60, CONTRA) for d in range(7)], T0
    )  # seven more sessions of a game the office has played once
    play = cat.play(CONTRA)
    assert play is not None
    assert play.sessions == 8 and len(play.recent) == 5
    assert play.recent[0].started_at == "2026-11-16T10:00:00Z"


@pytest.mark.anyio
async def test_a_session_nothing_matched_is_not_attributed(
    sim: Simulation, db: Database, registry: DeviceRegistry
) -> None:
    cat = await synced_with_history(sim, db, registry)
    before = cat.play(CONTRA)
    db.upsert_history(FR, [session(FR, "2026-11-20T10:00:00Z", 900, None, name="Contra")], T0)
    assert cat.play(CONTRA) == before


async def running(registry: DeviceRegistry, device: str) -> None:
    for _ in range(500):
        if registry.status(device).now_playing is not None:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("now playing never arrived")


@pytest.mark.anyio
async def test_a_running_session_is_playing_on_and_counted_once(
    sim: Simulation, db: Database, registry: DeviceRegistry
) -> None:
    cat = await synced_with_history(sim, db, registry)
    before = cat.play(METROID_USA)
    assert before is not None and before.playing_on is None
    media = next(m for m in family(sim).fake.media if m["name"] == "Super Metroid" and "USA" in m["path"])
    await family(sim).fake.play(media["mediaId"])
    await running(registry, FR)
    for _ in range(2):  # the session is stored as it runs and read again: updated, never added twice
        db.upsert_history(FR, [session(FR, "2026-11-20T10:00:00Z", 90, METROID_USA, ended=False)], T0)
    play = cat.play(METROID_EUR)  # the other version's id finds the same tile
    assert play is not None and play.playing_on == FR
    assert play.sessions == before.sessions + 1
    other = cat.play(SONIC)
    assert other is not None and other.playing_on is None


@pytest.mark.anyio
async def test_as_of_is_the_oldest_ingest_among_offline_devices_that_have_the_game(
    sim: Simulation, db: Database, registry: DeviceRegistry
) -> None:
    cat = await synced_with_history(sim, db, registry)
    stamp = db.history_as_of(OFFICE)
    assert stamp is not None
    for game in (SONIC, CONTRA, METROID_USA, METROID_EUR):
        play = cat.play(game)
        assert play is not None and play.as_of is None  # everyone is online
    office(sim).fake.refuse = True
    for _ in range(500):
        if not registry.status(OFFICE).online:
            break
        await asyncio.sleep(0.01)
    assert not registry.status(OFFICE).online
    for game in (SONIC, CONTRA, METROID_USA):  # the office has these
        play = cat.play(game)
        assert play is not None and play.as_of == stamp, game
    europe = cat.play(METROID_EUR)  # the office has the tile through its USA version
    assert europe is not None and europe.as_of == stamp
    only_family = cat.play(game_id("NES", "Family Only Quest (USA).nes"))  # not on the office
    assert only_family is not None and only_family.as_of is None
