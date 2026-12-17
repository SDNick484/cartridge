"""A Batocera machine through the Zaparoo target (spec 6.2, 11): one simulated MiSTer and one simulated Batocera.

`family-room` is a MiSTer (`/media/fat/games/<system id>/...`); `game-room` is Batocera (`/userdata/roms/<folder>/...`,
with folders such as `megadrive` for Zaparoo's `Genesis`). The two share Super Metroid, Sonic and Façade at the same
path inside the system folder, so each is one game available on both. Gunstar Heroes sits in a subfolder on Batocera
only, so it is two games.
"""

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from cartridge import zaparoo_client as zc
from cartridge.catalog import Catalog
from cartridge.config import load_devices, load_settings
from cartridge.core import Background, Core, build_core, close_core
from cartridge.db import Database
from cartridge.errors import ApiError
from cartridge.events import EventHub
from cartridge.ids import game_id
from cartridge.launch import LaunchRequest, LaunchService
from cartridge.registry import DeviceRegistry
from cartridge.sim.fake_zaparoo import FakeZaparoo
from cartridge.sim.harness import Simulation
from cartridge.web.lan import build_lan_app
from tests.helpers import W, wait_for

pytestmark = pytest.mark.anyio

SHARED = ("Super Metroid", "Sonic the Hedgehog", "Façade & Friends: Part II")
SONIC = game_id("Genesis", "Sonic the Hedgehog (USA, Europe).md")
METROID = game_id("SNES", "Super Metroid (USA).sfc")


@pytest.fixture
async def mixed(tmp_path: Path) -> AsyncIterator[Simulation]:
    s = Simulation(tmp_path)
    await s.add("family_room")
    await s.add("game_room")
    yield s
    await s.stop()


def batocera(sim: Simulation) -> FakeZaparoo:
    return sim.devices[1].fake


@pytest.fixture
async def registry(mixed: Simulation, tmp_path: Path) -> AsyncIterator[DeviceRegistry]:
    reg = DeviceRegistry(load_devices(mixed.write_devices(tmp_path / "devices.yaml")))
    await reg.start()
    await wait_for(lambda: all(reg.status(n).online for n in reg.names()))
    yield reg
    await reg.close()


@pytest.fixture
async def catalog(db: Database, registry: DeviceRegistry) -> Catalog:
    cat = Catalog(db, registry, EventHub())
    for name in ("family-room", "game-room"):
        assert (await cat.sync(name)).status == "ok"
    return cat


def ids_titled(db: Database, title: str) -> list[str]:
    return [r["id"] for r in db._conn.execute("SELECT id FROM games WHERE title = ?", (title,)).fetchall()]


async def test_the_simulated_device_is_batocera(mixed: Simulation, registry: DeviceRegistry, tmp_path: Path) -> None:
    status = registry.status("game-room")
    assert status.online and status.version == "2.20.0"
    devices = load_devices(tmp_path / "devices.yaml").devices
    (cabinet,) = [d for d in devices if d.name == "game-room"]
    assert (cabinet.platform, cabinet.strip_prefixes) == ("batocera", ("/userdata/roms",))
    assert all(m["path"].startswith("/userdata/roms/") for m in batocera(mixed).media)
    assert any(m["path"].startswith("/userdata/roms/megadrive/") for m in batocera(mixed).media)


async def test_shared_games_appear_once_and_are_available_on_both(db: Database, catalog: Catalog) -> None:
    for title in SHARED:
        # A title can have other versions on one machine only (Super Metroid, Europe): exactly one id is shared.
        shared = [g for g in ids_titled(db, title) if set(db.presence([g])[g]) == {"family-room", "game-room"}]
        (gid,) = shared
        presence = db.presence([gid])[gid]
        assert all(p.present and p.system_available for p in presence.values()), (title, presence)
    assert db.presence([SONIC])[SONIC]["game-room"].present  # Genesis from the `megadrive` folder


async def test_same_game_at_another_sub_path_is_two_games(db: Database, catalog: Catalog) -> None:
    gunstars = ids_titled(db, "Gunstar Heroes")
    assert len(gunstars) == 2
    on = {gid: set(db.presence([gid])[gid]) for gid in gunstars}
    assert sorted(on.values(), key=sorted) == [{"family-room"}, {"game-room"}]
    assert game_id("Genesis", "Shmups/Gunstar Heroes (USA).md") in on


async def test_device_only_games_stay_on_their_device(db: Database, catalog: Catalog) -> None:
    for title, device in (("Family Only Quest", "family-room"), ("Game Room Only Quest", "game-room")):
        (gid,) = ids_titled(db, title)
        assert set(db.presence([gid])[gid]) == {device}
    (bobble,) = ids_titled(db, "Puzzle Bobble")  # the `mame` folder is Zaparoo's `Arcade`
    assert bobble == game_id("Arcade", "pbobble.zip")


@pytest.fixture
async def service(db: Database, registry: DeviceRegistry, catalog: Catalog) -> LaunchService:
    return LaunchService(catalog, registry, db, EventHub())


async def test_launch_on_batocera(mixed: Simulation, registry: DeviceRegistry, service: LaunchService) -> None:
    fake = batocera(mixed)
    result = await service.launch(LaunchRequest("game-room", SONIC, False, str(uuid.uuid4())))
    assert result == {"device": "game-room", "game": SONIC, "started": True}
    assert (
        fake.active is not None
        and fake.active["mediaPath"] == "/userdata/roms/megadrive/Sonic the Hedgehog (USA, Europe).md"
    )
    assert fake.methods.count("run") == 1 and "stop" not in fake.methods
    await wait_for(lambda: registry.status("game-room").now_playing is not None)
    playing = registry.status("game-room").now_playing
    assert playing is not None and playing.media_name == "Sonic the Hedgehog"


async def test_replace_and_return_to_menu_on_batocera(
    mixed: Simulation, registry: DeviceRegistry, service: LaunchService
) -> None:
    fake = batocera(mixed)
    await service.launch(LaunchRequest("game-room", SONIC, False, "first"))
    await wait_for(lambda: registry.status("game-room").now_playing is not None)
    with pytest.raises(ApiError) as busy:
        await service.launch(LaunchRequest("game-room", METROID, False, "second"))
    assert busy.value.code == "playing"
    await service.launch(LaunchRequest("game-room", METROID, True, "third"))
    methods = fake.methods
    assert methods.index("stop") < len(methods) - 1 - methods[::-1].index("run")
    assert fake.active is not None and fake.active["mediaName"] == "Super Metroid"
    assert await service.return_to_menu("game-room") == {"device": "game-room", "stopped": True}
    assert fake.active is None
    assert fake.history[0]["mediaName"] == "Super Metroid"
    await wait_for(lambda: registry.status("game-room").now_playing is None)


async def test_a_missing_emulator_says_emulator(mixed: Simulation, service: LaunchService) -> None:
    batocera(mixed).run_error = "launch_repair"
    with pytest.raises(ApiError) as caught:
        await service.launch(LaunchRequest("game-room", SONIC, False, "x"))
    assert caught.value.code == "launch_failed"
    assert "emulator is installed" in caught.value.message and "Game Room" in caught.value.message


async def test_connection_refused_points_at_the_batocera_section(
    mixed: Simulation, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(zc, "BACKOFF_START", 0.05)
    batocera(mixed).refuse = True
    reg = DeviceRegistry(load_devices(mixed.write_devices(tmp_path / "devices.yaml")))
    await reg.start()
    try:
        await wait_for(lambda: reg.status("game-room").state == "offline")
        message = reg.status("game-room").message or ""
        assert 'README section "Batocera"' in message and "MiSTer" not in message
    finally:
        await reg.close()


@pytest.fixture
async def core(mixed: Simulation, tmp_path: Path) -> AsyncIterator[Core]:
    settings = load_settings({"REMOTE_ENABLED": "0", "DATA_DIR": str(tmp_path / "data"), "ART_ONLINE": "0"})
    devices = load_devices(mixed.write_devices(tmp_path / "devices.yaml"))
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(404)))
    built = await build_core(settings, devices, http=http)
    background = Background(built, interval=86400)
    background.start()
    names = built.registry.names()

    def ready() -> bool:
        states = [built.catalog.sync_state(n) for n in names]
        synced = all(st is not None and st.status == "ok" and not st.running for st in states)
        return synced and all(built.db.history_as_of(n) is not None for n in names) and len(background._tasks) == 1

    for _ in range(2000):
        if ready():
            break
        await asyncio.sleep(0.01)
    else:
        await close_core(built)
        pytest.fail("the startup sync and history ingest never finished")
    yield built
    await close_core(built)


async def test_no_batocera_path_reaches_the_browser(core: Core, mixed: Simulation) -> None:
    app = build_lan_app(core, frozenset({"cartridge.local"}))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://cartridge.local") as client:
        r = await client.post(
            "/api/launch",
            headers=W,
            json={"device": "game-room", "game": SONIC, "replace": False, "request_id": str(uuid.uuid4())},
        )
        assert r.status_code == 200
        bodies = [
            (await client.get(path, params=params)).text
            for path, params in (
                ("/api/games", {"limit": 500, "only_device": "0"}),
                ("/api/games", {"limit": 500, "device": "game-room"}),
                ("/api/devices", {}),
                ("/api/recent", {}),
                ("/api/systems", {}),
            )
        ]
    games = json.loads(bodies[0])["games"]
    sonic = next(g for g in games if g["id"] == SONIC)
    assert set(sonic["devices"]) >= {"family-room", "game-room"}
    needles = ["/userdata", "megadrive/", "Shmups/", "mame/", "127.0.0.1"]
    needles += [m["path"] for m in batocera(mixed).media]
    for body in bodies:
        for needle in needles:
            assert needle not in json.dumps(json.loads(body), ensure_ascii=False) and needle not in body, needle


async def test_a_batocera_session_is_matched_and_counted_as_one_tile(db: Database, catalog: Catalog) -> None:
    await catalog.ingest_history("game-room")
    await catalog.ingest_history("family-room")
    (row,) = [r for r in db.recent_history(50) if r.device == "game-room"]
    assert row.game_id == SONIC and row.ended_at  # the path under /userdata/roms resolved through the indexed one
    sonic = next(t for t in db.played_tiles(None, "time", 10) if t.game_id == SONIC)
    assert sonic.sessions == 4  # three on the MiSTer and one on Batocera: one tile
    assert sonic.seconds == 1800 + 600 + 1500 + 300
    assert {d.key for d in db.played_by_device(None)} == {"game-room", "family-room"}


async def test_a_batocera_row_without_metadata_tags_keeps_the_misters(catalog: Catalog, db: Database) -> None:
    # game-room syncs after family-room and sends only extension tags (or none): what the MiSTer said stays
    meta = db.game_meta(METROID)
    assert meta is not None and (meta.year, meta.developer, meta.genres) == (1994, "Nintendo", ["Action", "Adventure"])
    batocera_only = ids_titled(db, "Game Room Only Quest")[0]
    empty = db.game_meta(batocera_only)
    assert empty is not None and (empty.year, empty.players, empty.genres, empty.boards) == (None, None, [], [])
    about = await catalog.about(batocera_only)  # media.meta on Batocera has no description: nothing to show
    assert about is not None and about.description is None and about.images == [] and about.online
