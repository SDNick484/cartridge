"""Metadata from Zaparoo (spec 6.3, 7.1, 10): tag parsing, storage, the four filters and their facets, and the
launch sheet's About section (description, stored fields, screenshots and title shots)."""

from __future__ import annotations

import json
import random
import sqlite3
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from cartridge.art import ArtCache
from cartridge.catalog import DESCRIPTION_MAX, SHOT_KINDS, clean_description
from cartridge.core import Core
from cartridge.db import _MIGRATIONS, Database, GameFilter
from cartridge.sim.harness import Simulation
from cartridge.targets.base import GameMeta
from cartridge.targets.zaparoo import _property, parse_tags
from cartridge.web.remote import build_remote_app
from tests.conftest import family, office
from tests.helpers import jwt_header, make_verifier, wait_for

pytestmark = pytest.mark.anyio

T0 = "2026-11-07T10:00:00Z"

# -- parsing: the shapes seen on a real MiSTer ---------------------------------------------------------------------


def test_real_tag_shapes() -> None:
    meta = parse_tags(
        [
            {"type": "players", "tag": "2"},
            {"type": "players", "tag": "simultaneous"},
            {"type": "genre", "tag": "shmup:v"},
            {"type": "developer", "tag": "capcom", "label": "Capcom"},
            {"type": "year", "tag": "1991"},
            {"type": "arcadeboard", "tag": "cps1", "label": "CPS-1"},
            {"type": "input", "tag": "joystick:8"},
            {"type": "region", "tag": "us"},
            {"type": "publisher", "tag": "capcom"},
            {"type": "extension", "tag": "mra"},
        ]
    )
    assert meta == GameMeta(1991, 2, "Capcom", (("shmup", "Shmup"),), (("cps1", "CPS-1"),))


def test_players_is_the_largest_number_and_words_are_ignored() -> None:
    assert parse_tags([{"type": "players", "tag": "simultaneous"}]).players is None
    assert parse_tags([{"type": "players", "tag": "1"}, {"type": "players", "tag": "4"}]).players == 4
    assert parse_tags([{"type": "players", "tag": "0"}, {"type": "players", "tag": "²"}]).players is None


def test_genres_are_top_level_once_each() -> None:
    meta = parse_tags(
        [
            {"type": "genre", "tag": "shmup:v"},
            {"type": "genre", "tag": "shmup:h"},
            {"type": "genre", "tag": "beat-em-up"},
            {"type": "genre", "tag": "shmup", "label": "Shoot 'em up"},
        ]
    )
    assert meta.genres == (("shmup", "Shoot 'em up"), ("beat-em-up", "Beat em up"))


@pytest.mark.parametrize(
    ("tag", "year"), [("1991", 1991), ("1991-05-12", 1991), ("19915", None), ("1066", None), ("199x", None)]
)
def test_year_forms(tag: str, year: int | None) -> None:
    assert parse_tags([{"type": "year", "tag": tag}]).year == year


@pytest.mark.parametrize(
    "tags",
    [
        None,
        "genre",
        [],
        ["genre"],
        [{"type": "genre"}],
        [{"tag": "shmup"}],
        [{"type": "genre", "tag": 7}],
        [{"type": "something-new", "tag": "x"}],
        [{"type": "developer", "tag": "/media/fat/games/x"}],
        [{"type": "genre", "tag": "a\\b"}],
        [{"type": "arcadeboard", "tag": "x" * 65}],
        [{"type": "developer", "tag": "bad\x00name"}],
    ],
)
def test_missing_unknown_or_unsafe_tags_are_harmless(tags: object) -> None:
    assert parse_tags(tags) == GameMeta()


def test_a_label_with_a_path_falls_back_to_the_value() -> None:
    meta = parse_tags([{"type": "developer", "tag": "capcom", "label": "/userdata/roms/x"}])
    assert meta.developer == "capcom"


# -- storage, filters and facets -----------------------------------------------------------------------------------


@pytest.fixture
def db() -> Database:
    d = Database.memory()
    d.upsert_system("Arcade", "Arcade", None, None)
    d.upsert_system("SNES", "Super Nintendo", None, None)
    return d


def add(db: Database, gid: str, title: str, meta: GameMeta, system: str = "Arcade") -> None:
    db.upsert_game(gid, system, title, T0)
    db.upsert_device_media("family-room", gid, f"ref-{gid}", f"/media/{gid}", f"{gid}.mra", T0)
    db.set_game_meta(gid, meta)


def cps(*genres: str, year: int = 1991, players: int = 2) -> GameMeta:
    return GameMeta(year, players, "Capcom", tuple((g, g.title()) for g in genres), (("cps1", "CPS-1"),))


@pytest.fixture
def arcade(db: Database) -> Database:
    """Arcade: two CPS-1 games, Pac-Man; Raiden has a primary on another board and an alternate on CPS-1."""
    add(db, "sf2", "Street Fighter II", cps("fighting"))
    add(db, "gng", "Ghouls'n Ghosts", cps("platform", "action", year=1988))
    add(db, "pac", "Pac-Man", GameMeta(1980, 2, "Namco", (("maze", "Maze"),), (("namco-pacman", "Namco Pac-Man"),)))
    add(db, "r1", "Raiden II", GameMeta(1993, 2, "Seibu", (("shmup", "Shmup"),), (("seibu", "Seibu SPI"),)))
    add(db, "r2", "Raiden II", cps("fighting", year=1975, players=4))
    db.set_grouping([("raiden", "USA", 0, "r1"), ("raiden", "Japan", 1, "r2")])
    add(db, "sm", "Super Metroid", GameMeta(1994, 1, None, (("action", "Action"),)), system="SNES")
    return db


def titles(db: Database, **kw: object) -> list[str]:
    rows, _ = db.query_games(GameFilter(**kw), offset=0, limit=100)  # type: ignore[arg-type]
    return [r.title for r in rows]


def test_each_filter(arcade: Database) -> None:
    assert titles(arcade, board="cps1") == ["Ghouls'n Ghosts", "Street Fighter II"]
    assert titles(arcade, genre="fighting") == ["Street Fighter II"]  # Raiden's primary isn't a fighting game
    assert titles(arcade, genre="action") == ["Ghouls'n Ghosts", "Super Metroid"]
    assert titles(arcade, players=2, system="Arcade") == [
        "Ghouls'n Ghosts",
        "Pac-Man",
        "Raiden II",
        "Street Fighter II",
    ]
    assert titles(arcade, players=3) == []  # only Raiden's alternate is for four
    assert titles(arcade, players=1, system="SNES") == ["Super Metroid"]
    assert titles(arcade, decade=1980) == ["Ghouls'n Ghosts", "Pac-Man"]
    assert titles(arcade, decade=1990, system="Arcade") == ["Raiden II", "Street Fighter II"]
    assert titles(arcade, decade=1970) == []
    assert titles(arcade, board="seibu") == ["Raiden II"]


def test_filters_combine_with_each_other_and_the_rest(arcade: Database) -> None:
    assert titles(arcade, board="cps1", genre="platform") == ["Ghouls'n Ghosts"]
    assert titles(arcade, board="cps1", decade=1990) == ["Street Fighter II"]
    assert titles(arcade, board="cps1", decade=1990, players=2, genre="fighting") == ["Street Fighter II"]
    assert titles(arcade, board="cps1", genre="maze") == []
    assert titles(arcade, board="cps1", q="ghouls") == ["Ghouls'n Ghosts"]
    arcade.set_favorite("sf2", True, T0)
    assert titles(arcade, board="cps1", favorites=True) == ["Street Fighter II"]
    assert titles(arcade, board="cps1", present_on="office") == []
    assert titles(arcade, genre="action", pinned=True, ribbon=("snes",)) == ["Super Metroid"]
    rows, total = arcade.query_games(GameFilter(board="cps1"), offset=1, limit=1)
    assert [r.title for r in rows] == ["Street Fighter II"] and total == 2


def test_the_pick_honors_the_metadata_filters(arcade: Database) -> None:
    picked = {arcade.pick_game(GameFilter(board="cps1"), random.Random(s)) for s in range(40)}
    assert {r.id for r in picked if r is not None} == {"sf2", "gng"}
    assert arcade.pick_game(GameFilter(board="cps1", genre="maze"), random.Random(1)) is None


def test_facets_count_tiles_by_their_primary(arcade: Database) -> None:
    f = arcade.facets(GameFilter(system="Arcade"))
    assert [(v.value, v.label, v.count) for v in f.boards] == [
        ("cps1", "CPS-1", 2),  # Raiden's alternate is on CPS-1 too, but the tile is its primary's
        ("namco-pacman", "Namco Pac-Man", 1),
        ("seibu", "Seibu SPI", 1),
    ]
    assert [(v.value, v.count) for v in f.genres] == [
        ("action", 1),
        ("fighting", 1),
        ("maze", 1),
        ("platform", 1),
        ("shmup", 1),
    ]
    assert [(v.value, v.label, v.count) for v in f.decades] == [("1980", "1980s", 2), ("1990", "1990s", 2)]
    assert [(v.value, v.label, v.count) for v in f.players] == [("2", "2+ players", 4)]


def test_facets_count_under_every_other_filter_but_their_own(arcade: Database) -> None:
    f = arcade.facets(GameFilter(system="Arcade", board="cps1", decade=1990))
    assert [(v.value, v.count) for v in f.boards] == [("cps1", 1), ("seibu", 1)]  # board left out, decade kept
    assert [(v.value, v.count) for v in f.decades] == [("1980", 1), ("1990", 1)]  # decade left out, board kept
    assert [(v.value, v.count) for v in f.genres] == [("fighting", 1)]
    every = arcade.facets(GameFilter())
    assert [(v.value, v.label, v.count) for v in every.players] == [("2", "2+ players", 4)]  # 1-player isn't offered
    assert [v.value for v in arcade.facets(GameFilter(system="SNES")).boards] == []


def test_players_facet_counts_at_least(db: Database) -> None:
    for gid, n in (("a", 1), ("b", 2), ("c", 2), ("d", 4)):
        add(db, gid, gid.upper(), GameMeta(players=n))
    assert [(v.value, v.label, v.count) for v in db.facets(GameFilter()).players] == [
        ("2", "2+ players", 3),
        ("4", "4+ players", 1),
    ]
    assert titles(db, players=2) == ["B", "C", "D"]


def test_a_row_without_tags_never_erases_what_another_device_said(db: Database) -> None:
    add(db, "sf2", "Street Fighter II", cps("fighting"))
    db.set_game_meta("sf2", GameMeta())  # a Batocera row with no tags
    db.set_game_meta("sf2", GameMeta(developer="CAPCOM"))  # a row that only names the developer
    meta = db.game_meta("sf2")
    assert meta is not None
    assert (meta.year, meta.players, meta.developer, meta.genres, meta.boards) == (
        1991,
        2,
        "CAPCOM",
        ["Fighting"],
        ["CPS-1"],
    )
    db.set_game_meta("sf2", GameMeta(genres=(("action", "Action"),)))  # a kind the row has replaces that kind
    meta = db.game_meta("sf2")
    assert meta is not None and meta.genres == ["Action"] and meta.boards == ["CPS-1"]
    assert db.game_meta("nope") is None


def test_a_database_from_before_metadata_gains_it_empty(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    old = sqlite3.connect(path, isolation_level=None)
    for n, script in enumerate(_MIGRATIONS[:4], start=1):
        old.executescript(f"BEGIN;\n{script}\nPRAGMA user_version = {n};\nCOMMIT;")
    old.execute("INSERT INTO systems(id, name) VALUES ('SNES', 'Super Nintendo')")
    old.execute(
        "INSERT INTO games(id, system_id, title, sort_title, first_seen, updated_at, group_key) "
        "VALUES ('g1', 'SNES', 'A', 'a', 't', 't', 'g1')"
    )
    old.close()
    d = Database.open(path)
    assert d._conn.execute("PRAGMA user_version").fetchone()[0] == len(_MIGRATIONS)  # every later migration ran too
    meta = d.game_meta("g1")
    assert meta is not None and (meta.year, meta.players, meta.developer, meta.genres) == (None, None, None, [])
    assert d.about("g1") is None
    d.close()


# -- descriptions ----------------------------------------------------------------------------------------------------


def test_a_description_is_plain_text_without_paths_or_control_characters() -> None:
    text = "Line one\r\ncontinues.\n\n\nSee /media/fat/games/SNES/x.sfc for\x07 more <b>bold</b>  text.\x00"
    assert clean_description(text) == "Line one continues.\n\nSee for more <b>bold</b> text."
    assert clean_description("AC/DC and 1/2 a km/h") == "AC/DC and 1/2 a km/h"  # not paths
    assert clean_description("   \n ") is None and clean_description(None) is None
    own = ["/media/fat/games/SNES/Super Metroid (USA).sfc", "Super Metroid (USA).sfc"]
    planted = "Found at /media/fat/games/SNES/Super Metroid (USA).sfc, also Super Metroid (USA).sfc here."
    assert clean_description(planted, own) == "Found at , also here."


def test_a_long_description_is_cut_at_a_word() -> None:
    cut = clean_description("word " * 1000)
    assert cut is not None and len(cut) <= DESCRIPTION_MAX + 1 and cut.endswith("word…")


# -- the About section and the shots, over the simulator -------------------------------------------------------------


async def ids(core: Core, title: str) -> list[str]:
    rows, _ = core.db.query_games(GameFilter(q=title, include_unavailable=True), offset=0, limit=5)
    return [m.id for m in core.db.group_members([r.group_key for r in rows])]


async def test_sync_stores_what_the_tags_say(core: Core) -> None:
    usa, europe = await ids(core, "Super Metroid")
    meta = core.db.game_meta(usa)
    assert meta is not None
    assert (meta.year, meta.players, meta.developer, meta.genres) == (1994, 1, "Nintendo", ["Action", "Adventure"])
    quest = (await ids(core, "Family Only Quest"))[0]
    empty = core.db.game_meta(quest)
    assert empty is not None and (empty.year, empty.genres) == (None, [])  # no tags beyond the extension


async def test_about_asks_an_online_device_once_and_keeps_the_answer(core: Core, sim: Simulation) -> None:
    usa = (await ids(core, "Super Metroid"))[0]
    before = len(family(sim).fake.methods) + len(office(sim).fake.methods)
    about = await core.catalog.about(usa)
    assert about is not None and about.online
    assert about.description is not None and about.description.startswith("Samus Aran returns")
    assert about.images == list(SHOT_KINDS) and (about.year, about.developer) == (1994, "Nintendo")
    calls = [m for d in (family(sim), office(sim)) for m in d.fake.methods]
    assert calls.count("media.meta") >= 1
    again = await core.catalog.about(usa)
    assert again == about
    after = len(family(sim).fake.methods) + len(office(sim).fake.methods)
    assert after - before == 1  # one media.meta in all: the second answer came from the database


async def test_about_for_a_version_without_a_description(core: Core) -> None:
    europe = (await ids(core, "Super Metroid"))[1]
    about = await core.catalog.about(europe)
    assert about is not None and about.online and about.description is None and about.images == []
    assert about.year == 1994  # what sync stored still shows


async def test_offline_about_shows_what_is_stored_and_no_images(core: Core, sim: Simulation) -> None:
    usa = (await ids(core, "Super Metroid"))[0]
    assert (await core.catalog.about(usa)) is not None  # asked once while online: the description is kept
    for dev in sim.devices:
        dev.fake.refuse = True
    await wait_for(lambda: not any(core.registry.status(n).online for n in core.registry.names()))
    sonic = (await ids(core, "Sonic the Hedgehog"))[0]
    offline = await core.catalog.about(sonic)
    assert offline is not None and not offline.online and offline.images == [] and offline.description is None
    assert (offline.year, offline.developer, offline.genres) == (1991, "Sega", ["Platform"])
    kept = await core.catalog.about(usa)
    assert kept is not None and not kept.online and kept.images == []
    assert kept.description is not None and kept.description.startswith("Samus")
    assert await core.catalog.about("aaaaaaaaaaaaaaaa") is None


async def test_about_ignores_a_stale_ref(core: Core, sim: Simulation) -> None:
    for dev in sim.devices:
        dev.fake.reindex()  # every media id moves: a stored ref now names nothing, or another file
    usa = (await ids(core, "Super Metroid"))[0]
    about = await core.catalog.about(usa)
    assert about is not None and about.description is None and core.db.about(usa) is None


async def test_shots_are_their_own_kind_and_never_a_cover(core: Core, sim: Simulation) -> None:
    usa = (await ids(core, "Super Metroid"))[0]
    shot = await core.art.shot(usa, "screenshot")
    title = await core.art.shot(usa, "titleshot")
    assert shot is not None and title is not None and shot.content_type == "image/png" and shot.body != title.body
    cover = await core.art.get(usa)
    assert cover is not None and cover.body not in (shot.body, title.body)
    row = core.db.art(usa)
    assert row is not None and row.file is not None and "shots" not in row.file
    cached = sorted(p.relative_to(core.art.art_dir).as_posix() for p in (core.art.art_dir / "shots").rglob("*.png"))
    assert cached == [f"shots/screenshot/{usa[:2]}/{usa}.png", f"shots/titleshot/{usa[:2]}/{usa}.png"]
    calls = len(family(sim).fake.methods) + len(office(sim).fake.methods)
    again = await core.art.shot(usa, "screenshot")
    assert again is not None and again.body == shot.body
    assert len(family(sim).fake.methods) + len(office(sim).fake.methods) == calls  # from the cache


async def test_a_kind_no_device_has_is_none_and_remembered(core: Core, sim: Simulation) -> None:
    sonic = (await ids(core, "Sonic the Hedgehog"))[0]
    assert await core.art.shot(sonic, "screenshot") is None
    calls = len(family(sim).fake.methods) + len(office(sim).fake.methods)
    assert await core.art.shot(sonic, "screenshot") is None
    assert len(family(sim).fake.methods) + len(office(sim).fake.methods) == calls  # the miss is remembered
    with pytest.raises(ValueError):
        await core.art.shot(sonic, "boxart")


async def test_an_upload_and_a_shot_live_apart(core: Core) -> None:
    usa = (await ids(core, "Super Metroid"))[0]
    art: ArtCache = core.art
    assert await art.shot(usa, "titleshot") is not None
    art.store_upload(usa, b"\x89PNG\r\n\x1a\n" + bytes(8), "image/png")
    assert (await art.get(usa)) is not None and core.db.art(usa) is not None
    assert core.db.art(usa).source == "upload"  # type: ignore[union-attr]
    shot = await art.shot(usa, "titleshot")
    assert shot is not None and shot.body != b"\x89PNG\r\n\x1a\n" + bytes(8)
    assert art.remove_upload(usa)
    assert (art.art_dir / "shots" / "titleshot" / usa[:2] / f"{usa}.png").is_file()


# -- the routes, on both apps ----------------------------------------------------------------------------------------


@pytest.fixture
async def remote(core: Core) -> AsyncIterator[httpx.AsyncClient]:
    app = build_remote_app(core, make_verifier())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://games.example.com", headers=jwt_header()
    ) as client:
        yield client


async def listed(client: httpx.AsyncClient, **params: object) -> list[str]:
    r = await client.get("/api/games", params={"limit": 500, **params})
    assert r.status_code == 200, r.text
    return [g["title"] for g in r.json()["games"]]


async def test_the_list_and_the_pick_take_the_metadata_filters(lan: httpx.AsyncClient) -> None:
    assert await listed(lan, system="SNES", genre="platform") == ["Donkey Kong Country"]
    assert await listed(lan, genre="platform") == ["Donkey Kong Country", "Sonic the Hedgehog"]
    assert await listed(lan, players=2, system="Genesis") == ["Gunstar Heroes"]
    assert await listed(lan, decade=1990, genre="shmup") == ["Gunstar Heroes"]
    assert await listed(lan, decade=1980) == ["Contra"]
    assert await listed(lan, genre="shmup", device="family-room") == ["Gunstar Heroes"]  # Contra: office only
    assert await listed(lan, genre="platform", q="sonic") == ["Sonic the Hedgehog"]
    assert await listed(lan, genre="platform", played="yes") == ["Sonic the Hedgehog"]
    for _ in range(10):
        r = await lan.get("/api/games/random", params={"genre": "platform", "players": 2})
        assert r.status_code == 200 and r.json()["title"] == "Donkey Kong Country"
    none = await lan.get("/api/games/random", params={"genre": "platform", "decade": 1980})
    assert none.status_code == 404 and none.json()["code"] == "no_match"


@pytest.mark.parametrize(
    ("param", "value"),
    [
        ("players", "0"),
        ("players", "two"),
        ("decade", "1995"),
        ("decade", "90"),
        ("genre", "x" * 65),
        ("board", "a\nb"),
    ],
)
async def test_a_bad_metadata_parameter_is_a_400(lan: httpx.AsyncClient, param: str, value: str) -> None:
    for path in ("/api/games", "/api/games/random", "/api/facets"):
        r = await lan.get(path, params={param: value})
        assert r.status_code == 400 and r.json()["code"] == "bad_request", (path, r.text)


async def test_facets_for_a_system(lan: httpx.AsyncClient) -> None:
    r = await lan.get("/api/facets", params={"system": "SNES"})
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {"genres", "players", "decades", "boards"}
    assert {g["value"]: g["count"] for g in body["genres"]} == {"action": 1, "adventure": 1, "platform": 1, "puzzle": 1}
    assert body["decades"] == [{"value": "1990", "label": "1990s", "count": 3}]  # Super Metroid's versions: one tile
    assert body["players"] == [{"value": "2", "label": "2+ players", "count": 2}]
    assert body["boards"] == []
    narrowed = (await lan.get("/api/facets", params={"system": "SNES", "genre": "platform"})).json()
    assert len(narrowed["genres"]) == 4  # its own kind isn't narrowed by itself
    assert narrowed["players"] == [{"value": "2", "label": "2+ players", "count": 1}]
    bad = await lan.get("/api/facets", params={"device": "nope"})
    assert bad.status_code == 404 and bad.json()["code"] == "unknown_device"


async def test_about_route_online(lan: httpx.AsyncClient, core: Core) -> None:
    usa = (await ids(core, "Super Metroid"))[0]
    r = await lan.get(f"/api/games/{usa}/about")
    assert r.status_code == 200
    about = r.json()
    assert set(about) == {"id", "year", "players", "developer", "genres", "boards", "description", "images", "online"}
    assert about["id"] == usa and about["online"] is True and about["description"].startswith("Samus")
    assert about["images"] == [
        {"kind": "screenshot", "url": f"/art/{usa}/screenshot"},
        {"kind": "titleshot", "url": f"/art/{usa}/titleshot"},
    ]
    for image in about["images"]:
        shot = await lan.get(image["url"])
        assert shot.status_code == 200 and shot.headers["content-type"] == "image/png"
        assert shot.headers["x-content-type-options"] == "nosniff" and shot.headers["etag"]
        again = await lan.get(image["url"], headers={"If-None-Match": shot.headers["etag"]})
        assert again.status_code == 304
    detail = (await lan.get(f"/api/games/{usa}")).json()
    assert "description" not in detail and "description" not in json.dumps((await lan.get("/api/games")).json())


async def test_about_and_shot_refusals(lan: httpx.AsyncClient, core: Core) -> None:
    sonic = (await ids(core, "Sonic the Hedgehog"))[0]
    for path, code in (
        ("/api/games/not-a-game/about", "unknown_game"),
        ("/api/games/aaaaaaaaaaaaaaaa/about", "unknown_game"),
        ("/art/aaaaaaaaaaaaaaaa/screenshot", "unknown_game"),
        (f"/art/{sonic}/boxart", "not_found"),
        (f"/art/{sonic}/..", "not_found"),
        (f"/art/{sonic}/screenshot", "no_image"),
    ):
        r = await lan.get(path)
        assert r.status_code == 404 and r.json()["code"] == code, path


async def test_offline_sheet(lan: httpx.AsyncClient, core: Core, sim: Simulation) -> None:
    for dev in sim.devices:
        dev.fake.refuse = True
    await wait_for(lambda: not any(core.registry.status(n).online for n in core.registry.names()))
    usa = (await ids(core, "Super Metroid"))[0]
    about = (await lan.get(f"/api/games/{usa}/about")).json()
    assert about["online"] is False and about["images"] == [] and about["description"] is None
    assert (about["year"], about["players"], about["developer"]) == (1994, 1, "Nintendo")
    assert about["genres"] == ["Action", "Adventure"]
    assert (await lan.get(f"/art/{usa}/screenshot")).json()["code"] == "no_image"


async def test_the_remote_app_serves_the_same_reads(remote: httpx.AsyncClient, core: Core) -> None:
    usa = (await ids(core, "Super Metroid"))[0]
    assert (await remote.get("/api/facets", params={"system": "SNES"})).status_code == 200
    about = await remote.get(f"/api/games/{usa}/about")
    assert about.status_code == 200 and about.json()["description"].startswith("Samus")
    assert (await remote.get(f"/art/{usa}/titleshot")).status_code == 200
    assert await listed(remote, genre="platform", system="Genesis") == ["Sonic the Hedgehog"]
    assert (await remote.get("/api/facets", headers={"Cf-Access-Jwt-Assertion": ""})).status_code == 403


def test_description_property_shapes() -> None:
    key = "property:description"
    assert _property({key: "A"}, key) == "A"
    assert _property([{"key": key, "value": "B"}, {"key": "other", "value": "x"}], key) == "B"
    assert _property({key: {"text": "C"}}, key) == "C"
    for odd in (None, "x", [], {key: " "}, {key: 7}, [{"key": "other", "value": "x"}]):
        assert _property(odd, key) is None
