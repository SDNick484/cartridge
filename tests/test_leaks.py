"""The leak test (spec 9.1): no JSON either app sends may contain a path or a host.

One scenario drives both apps over the synced simulation, after a launch, a quit and a history
ingest, so now-playing, last-launched and recent are all populated. Every string in every JSON body
(keys included) and in the first SSE frames is checked against the paths and hosts the server knows,
and against the pre-launch hook URLs both devices have (spec 9.9): one hook that fails with
on_failure: continue (its launch carries a note) and one with on_failure: abort (its launch is refused).
"""

import asyncio
import json
import socket
import unicodedata
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from cartridge.core import Core
from cartridge.sim.fake_zaparoo import tiny_png
from cartridge.sim.harness import Simulation
from cartridge.web.lan import LAN_WRITE_ROUTES, build_lan_app
from cartridge.web.remote import build_remote_app
from tests.conftest import family, office
from tests.helpers import W, make_verifier, scope, token, wait_for
from tests.test_web_lan import METROID, SONIC

pytestmark = pytest.mark.anyio

LAN_HOST = "cartridge.local"
REMOTE_HOST = "games.example.com"
TITLES = ("Super Metroid", "Sonic the Hedgehog")
HOOK_SECRETS = ("leak-family-hook-secret", "leak-office-hook-secret")


def closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


HOOK_URLS = tuple(f"http://127.0.0.1:{closed_port()}/api/webhook/{secret}" for secret in HOOK_SECRETS)


@pytest.fixture
async def sim(sim: Simulation) -> Simulation:
    """The shared simulation, with a pre-launch hook on each device that nothing answers.

    Plus versions-shelf, whose games have versions under folders (`_alternatives`, a doubled folder), so the
    variant labels are walked too.
    """
    sim.pre_launch["family-room"] = {"url": HOOK_URLS[0]}
    sim.pre_launch["office"] = {"url": HOOK_URLS[1], "on_failure": "abort"}
    await sim.add("versions_shelf")
    return sim


def strings(value: Any) -> Iterator[str]:
    """Every string in a decoded JSON value: dict keys and values, recursively."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield str(key)
            yield from strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from strings(item)


def leaks(bodies: list[tuple[str, Any]], needles: list[str]) -> list[tuple[str, str, str]]:
    return [(label, needle, s) for label, body in bodies for s in strings(body) for needle in needles if needle in s]


def needle_list(core: Core, sim: Simulation) -> list[str]:
    raw: set[str] = {"/media/", "127.0.0.1", LAN_HOST, "/api/webhook", *HOOK_URLS, *HOOK_SECRETS}
    for dev in sim.devices:
        raw.update((dev.fake.host, f"{dev.fake.host}:{dev.fake.port}"))
        for m in dev.fake.media:
            raw.update((m["path"], m["relativePath"]))
    rows = core.db._conn.execute("SELECT abs_path, rel_path FROM device_media").fetchall()
    raw.update(str(v) for row in rows for v in row)
    return sorted({unicodedata.normalize(form, text) for text in raw if text for form in ("NFC", "NFD")})


async def sse_bodies(core: Core, app: Any, headers: list[tuple[bytes, bytes]], mode: str) -> list[tuple[str, Any]]:
    """hello plus two published events, read at the ASGI level (httpx buffers streaming bodies)."""
    chunks: asyncio.Queue[bytes] = asyncio.Queue()
    inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.body":
            chunks.put_nowait(message.get("body", b""))

    task = asyncio.create_task(app(scope("/api/events", headers), inbox.get, send))
    await wait_for(lambda: core.hub.client_count(mode) == 1)  # type: ignore[arg-type]
    core.hub.publish({"type": "device", "device": "family-room"})
    core.hub.publish({"type": "sync.started", "device": "office"})
    out: list[tuple[str, Any]] = []
    buf = b""
    try:
        while len(out) < 3:
            while b"\n\n" not in buf:
                buf += await asyncio.wait_for(chunks.get(), 5)
            raw, _, buf = buf.partition(b"\n\n")
            if raw.startswith(b":"):
                continue
            name, data = raw.decode().split("\n", 1)
            out.append((f"{mode} sse {name.removeprefix('event: ')}", json.loads(data.removeprefix("data: "))))
    finally:
        inbox.put_nowait({"type": "http.disconnect"})
        await asyncio.wait_for(task, 5)
    return out


def launch_body(device: str, game: str) -> str:
    return json.dumps({"device": device, "game": game, "replace": False, "request_id": str(uuid.uuid4())})


def test_walker_finds_planted_leaks() -> None:
    body = {"ok": ["fine", {"/media/fat/x": 1}], "deep": {"k": ["see 127.0.0.1:9"]}}
    found = leaks([("planted", body)], ["/media/", "127.0.0.1"])
    assert {n for _, n, _ in found} == {"/media/", "127.0.0.1"}
    nfd = unicodedata.normalize("NFD", "Pokémon.sfc")
    assert leaks([("nfd", [nfd])], [nfd]) and not leaks([("clean", ["Pokemon"])], [nfd])


async def test_no_response_leaks_a_path_or_host(core: Core, sim: Simulation) -> None:
    verifier = make_verifier()
    lan_app = build_lan_app(core, frozenset({LAN_HOST}))
    remote_app = build_remote_app(core, verifier)
    needles = needle_list(core, sim)  # before the scenario edits the fakes' media
    bodies: list[tuple[str, Any]] = []

    def record(label: str, r: httpx.Response) -> httpx.Response:
        if r.headers.get("content-type", "").startswith("application/json"):
            bodies.append((f"{label} {r.status_code}", r.json()))
        return r

    async with (
        httpx.AsyncClient(transport=httpx.ASGITransport(lan_app), base_url=f"http://{LAN_HOST}") as lan,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(remote_app),
            base_url=f"http://{REMOTE_HOST}",
            headers={"Cf-Access-Jwt-Assertion": token(), "cf-connecting-ip": "198.51.100.7"},
        ) as remote,
    ):
        # a launch, a quit and a history ingest, then a game running on the family-room device
        r = record("launch", await lan.post("/api/launch", content=launch_body("family-room", SONIC), headers=W))
        assert r.status_code == 200 and "pre-launch hook did not answer" in r.json()["note"]
        await family(sim).fake.quit_game()
        await wait_for(lambda: core.registry.status("family-room").now_playing is None)
        for name in ("family-room", "office"):
            await core.catalog.ingest_history(name)
        metroid = next(m for m in family(sim).fake.media if m["name"] == "Super Metroid")
        await family(sim).fake.play(metroid["mediaId"])
        await wait_for(lambda: core.registry.status("family-room").now_playing is not None)

        # a description that names the file's own path (spec 9.1): the About answer must drop it
        for dev in sim.devices:
            for m in dev.fake.media:
                if m.get("description"):
                    m["description"] += f" Stored at {m['path']} on this device."

        # a custom system icon: its route, with a version, is in /api/systems below
        (core.settings.data_dir / "icons").mkdir(exist_ok=True)
        (core.settings.data_dir / "icons" / "SNES.png").write_bytes(b"\x89PNG\r\n\x1a\n" + bytes(16))

        # every read route, on both apps
        for label, client in (("lan", lan), ("remote", remote)):
            for path in ("/api/config", "/api/devices", "/api/systems", "/api/recent", "/healthz"):
                if label == "remote" and path == "/healthz":
                    continue  # answered by the Access layer: {"status": ...} only, still walked below
                record(f"{label} {path}", await client.get(path))
            for path in ("/api/continue", "/api/stats?period=7d", "/api/stats?period=30d", "/api/stats?period=all"):
                record(f"{label} {path}", await client.get(path))
            record(f"{label} stats bad period", await client.get("/api/stats?period=1y"))
            record(f"{label} games", await client.get("/api/games?show_unavailable=1&limit=500"))
            record(f"{label} games office", await client.get("/api/games?device=office"))
            record(f"{label} games family", await client.get("/api/games?device=family-room&only_device=0"))
            record(f"{label} games q", await client.get("/api/games?q=sonic"))
            record(f"{label} games pinned", await client.get("/api/games?pinned=1&limit=500"))
            record(f"{label} random pinned", await client.get("/api/games/random?pinned=1"))
            record(f"{label} games played", await client.get("/api/games?played=yes&limit=500"))
            record(f"{label} games not played", await client.get("/api/games?played=no&favorites=1"))
            record(f"{label} games played bad", await client.get("/api/games?played=maybe"))
            record(f"{label} random played", await client.get("/api/games/random?played=no"))
            record(f"{label} games metadata", await client.get("/api/games?genre=platform&players=1&decade=1990"))
            record(f"{label} random metadata", await client.get("/api/games/random?genre=shmup&board=cps1"))
            record(f"{label} facets", await client.get("/api/facets?system=SNES"))
            record(f"{label} facets all", await client.get("/api/facets?show_unavailable=1&device=office"))
            record(f"{label} facets bad", await client.get("/api/facets?decade=5"))
            record(f"{label} random", await client.get("/api/games/random"))
            record(f"{label} random office", await client.get("/api/games/random?device=office"))
            record(f"{label} random none", await client.get("/api/games/random?q=zzzzzz"))
            record(f"{label} random unknown device", await client.get("/api/games/random?device=nope"))
            listing = (await client.get("/api/games?show_unavailable=1&limit=500")).json()["games"]
            assert listing
            for game in listing:
                record(f"{label} game", await client.get(f"/api/games/{game['id']}"))
                for version in game["variants"]:
                    about = record(f"{label} about", await client.get(f"/api/games/{version['id']}/about"))
                    for image in about.json()["images"]:
                        record(f"{label} shot", await client.get(image["url"]))
                    record(f"{label} no shot", await client.get(f"/art/{version['id']}/titleshot"))
            record(f"{label} unknown game", await client.get("/api/games/not-a-game"))
            record(f"{label} unknown device", await client.get("/api/games?device=nope"))
            record(f"{label} 404", await client.get("/nope"))
        record("remote healthz", await remote.get("/healthz"))
        record("remote no jwt", await remote.get("/api/games", headers={"Cf-Access-Jwt-Assertion": ""}))

        # SSE: the first three frames of each app
        bodies += await sse_bodies(core, lan_app, [(b"host", LAN_HOST.encode())], "lan")
        bodies += await sse_bodies(
            core,
            remote_app,
            [(b"host", REMOTE_HOST.encode()), (b"cf-access-jwt-assertion", token().encode())],
            "remote",
        )

        # remote: every write route is a 404
        for method, path in LAN_WRITE_ROUTES:
            url = path.format(name="family-room", id=SONIC)
            record(f"remote {method} {url}", await remote.request(method, url, content=b"{}", headers=W))

        # LAN writes and error responses
        playing = record("playing", await lan.post("/api/launch", content=launch_body("family-room", SONIC), headers=W))
        assert playing.status_code == 409 and playing.json()["code"] == "playing"
        assert playing.json()["now_playing"]["game"] == METROID
        aborted = record("aborted", await lan.post("/api/launch", content=launch_body("office", METROID), headers=W))
        assert aborted.status_code == 502 and aborted.json()["code"] == "hook_failed"
        unknown = record("unknown", await lan.post("/api/launch", content=launch_body("family-room", "x"), headers=W))
        assert unknown.status_code == 404 and unknown.json()["code"] == "unknown_game"
        writes = [  # (method, path template, expected status), one per LAN_WRITE_ROUTES entry but launch and menu
            ("POST", "/api/devices/{name}/sync", 202),
            ("POST", "/api/favorites/{id}", 200),
            ("DELETE", "/api/favorites/{id}", 200),
        ]
        for method, path, status in writes:
            assert (method, path) in LAN_WRITE_ROUTES
            url = path.format(name="office", id=SONIC)
            r = record(f"lan {method} {url}", await lan.request(method, url, content=b"{}", headers=W))
            assert r.status_code == status, url
        await wait_for(lambda: not core.catalog.sync_running("office"))
        # an uploaded cover (spec 8.4): the upload's answer, both apps' DTOs while it shows, a refusal, the removal
        image = {"Content-Type": "image/png", "X-Cartridge": "1"}
        cover_url = f"/api/games/{METROID}/art"
        up = record("lan cover", await lan.put(cover_url, content=tiny_png(), headers=image))
        assert up.status_code == 200 and up.json()["variants"][0]["uploaded_cover"] is True
        assert ("PUT", "/api/games/{id}/art") in LAN_WRITE_ROUTES
        for label, client in (("lan", lan), ("remote", remote)):
            record(f"{label} game with cover", await client.get(f"/api/games/{METROID}"))
            record(f"{label} games with cover", await client.get("/api/games?show_unavailable=1&limit=500"))
        refused = record("lan cover refused", await lan.put(cover_url, content=b"GIF89a", headers=image))
        assert refused.status_code == 415
        down = record("lan cover removed", await lan.request("DELETE", cover_url, content=b"{}", headers=W))
        assert down.status_code == 200 and ("DELETE", "/api/games/{id}/art") in LAN_WRITE_ROUTES
        missing = record("lan no cover", await lan.request("DELETE", cover_url, content=b"{}", headers=W))
        assert missing.status_code == 404
        # the ribbon chosen in the browser: the writes' answers, a refusal, and both apps' answers while it is stored
        assert ("PUT", "/api/ribbon") in LAN_WRITE_ROUTES and ("DELETE", "/api/ribbon") in LAN_WRITE_ROUTES
        stored = record("lan ribbon", await lan.put("/api/ribbon", content=b'{"systems": ["snes", "NES"]}', headers=W))
        assert stored.status_code == 200
        for label, client in (("lan", lan), ("remote", remote)):
            for path in ("/api/config", "/api/systems", "/api/games?pinned=1&limit=500"):
                got = record(f"{label} stored ribbon {path}", await client.get(path))
                if path == "/api/config":  # the flag is all a stored ribbon adds: no setting value, no ids
                    assert set(got.json()) == {"mode", "version", "devices_configured", "synced", "ribbon_stored"}
        refused_ribbon = record(
            "lan ribbon refused", await lan.put("/api/ribbon", content=b'{"systems": ["x"]}', headers=W)
        )
        assert refused_ribbon.status_code == 400
        reset = record("lan ribbon reset", await lan.request("DELETE", "/api/ribbon", content=b"{}", headers=W))
        # ratings: the writes' answers and errors, then both apps' DTOs and stats while a game is rated
        rate_url = f"/api/games/{METROID}/rating"
        assert ("PUT", "/api/games/{id}/rating") in LAN_WRITE_ROUTES
        assert ("DELETE", "/api/games/{id}/rating") in LAN_WRITE_ROUTES
        rated = record("lan rating", await lan.put(rate_url, content=b'{"stars": 3.5}', headers=W))
        assert rated.status_code == 200 and rated.json()["rating"] == 3.5
        refused_rating = record("lan rating refused", await lan.put(rate_url, content=b'{"stars": 7}', headers=W))
        assert refused_rating.status_code == 400
        for label, client in (("lan", lan), ("remote", remote)):
            record(f"{label} game with rating", await client.get(f"/api/games/{METROID}"))
            record(f"{label} games with rating", await client.get("/api/games?show_unavailable=1&limit=500"))
            rated_stats = record(f"{label} stats with rating", await client.get("/api/stats?period=all"))
            assert rated_stats.json()["ratings"]["top"][0]["game"] == METROID
        unrated = record("lan rating cleared", await lan.request("DELETE", rate_url, content=b"{}", headers=W))
        assert unrated.status_code == 200 and unrated.json()["rating"] is None
        none_left = record("lan no rating", await lan.request("DELETE", rate_url, content=b"{}", headers=W))
        assert none_left.status_code == 404
        assert reset.status_code == 200
        none = record("lan ribbon none", await lan.request("DELETE", "/api/ribbon", content=b"{}", headers=W))
        assert none.status_code == 404
        # a system icon uploaded in the browser (spec 10): the answers, both apps' systems while it shows, a refusal
        assert ("PUT", "/api/systems/{id}/icon") in LAN_WRITE_ROUTES
        assert ("DELETE", "/api/systems/{id}/icon") in LAN_WRITE_ROUTES
        icon_url = "/api/systems/NES/icon"
        icon_up = record("lan icon", await lan.put(icon_url, content=tiny_png(), headers=image))
        assert icon_up.status_code == 200 and icon_up.json()["icon_uploaded"] is True
        assert set(icon_up.json()) == {
            "id",
            "name",
            "manufacturer",
            "game_count",
            "pinned",
            "icon_url",
            "icon_uploaded",
        }
        for label, client in (("lan", lan), ("remote", remote)):
            got = record(f"{label} systems with icon", await client.get("/api/systems"))
            urls = {s["id"]: s["icon_url"] for s in got.json()}
            assert urls["NES"].startswith("/icons/NES?v=") and "uploads" not in json.dumps(got.json())
            record(f"{label} uploaded icon", await client.get(urls["NES"]))
        icon_refused = record("lan icon refused", await lan.put(icon_url, content=b"GIF89a", headers=image))
        assert icon_refused.status_code == 415
        icon_down = record("lan icon removed", await lan.request("DELETE", icon_url, content=b"{}", headers=W))
        assert icon_down.status_code == 200 and icon_down.json()["icon_uploaded"] is False
        icon_none = record("lan no icon", await lan.request("DELETE", icon_url, content=b"{}", headers=W))
        assert icon_none.status_code == 404
        menu = record("lan menu", await lan.post("/api/devices/family-room/menu", content=b"{}", headers=W))
        assert menu.status_code == 200
        await wait_for(lambda: core.registry.status("family-room").now_playing is None)

        # gone: the item vanished from the device and the launch's own resync finds out
        fake = family(sim).fake
        fake.media[:] = [m for m in fake.media if m["name"] != "Sonic the Hedgehog"]
        fake.reindex()
        gone = record("gone", await lan.post("/api/launch", content=launch_body("family-room", SONIC), headers=W))
        assert gone.status_code == 410 and gone.json()["code"] == "gone"
        assert office(sim).fake.media  # untouched

        # a launch_repair failure whose Core reason is a path
        fake.media.append({**metroid, "mediaId": 9001, "name": "Repair Me", "relativePath": "SNES/r.sfc"})
        fake.reindex()
        await lan.post("/api/devices/family-room/sync", content=b"{}", headers=W)
        await wait_for(lambda: not core.catalog.sync_running("family-room"))
        repair = next(g for g in (await lan.get("/api/games?q=repair")).json()["games"])
        fake.run_error = "launch_repair"
        fake.run_reason = f"cannot open {metroid['path']}"
        body = launch_body("family-room", repair["id"])
        failed = record("repair", await lan.post("/api/launch", content=body, headers=W))
        assert failed.status_code == 502 and failed.json()["code"] == "launch_failed"

    assert len(needles) > 10 and "/media/" in needles and set(HOOK_URLS) <= set(needles)
    assert len(bodies) > 40
    for label in ("lan sse hello", "remote sse hello"):
        assert any(lbl == label for lbl, _ in bodies), label
    by_label = {lbl: body for lbl, body in bodies}
    assert by_label["lan /api/recent 200"] and by_label["remote /api/recent 200"]  # history was ingested
    for label in ("lan", "remote"):  # the stats walk ran over real sessions
        assert by_label[f"{label} /api/stats?period=all 200"]["totals"]["sessions"] > 4
        library = by_label[f"{label} /api/stats?period=all 200"]["library"]  # walked for leaks with the rest
        assert library["totals"]["games"] > 4 and library["systems"] and library["devices"]
        assert by_label[f"{label} /api/continue 200"]
    for label in ("lan", "remote"):  # the icon field was walked: a custom one and a bundled one
        urls = {s["id"]: s["icon_url"] for s in by_label[f"{label} /api/systems 200"]}
        assert urls["SNES"].startswith("/icons/SNES?v=") and urls["NES"] == "/static/icons/nes.svg"
    assert any(d["now_playing"] for d in by_label["lan /api/devices 200"])  # something was running
    assert any(d["last_launched"] for d in by_label["lan /api/devices 200"])
    seen = [s for _, body in bodies for s in strings(body)]
    for title in TITLES:  # the walk ran over real catalog data
        assert any(title in s for s in seen), title
    plays = [body["play"] for lbl, body in bodies if lbl.endswith(" game 200") and "play" in body]
    assert any(p["sessions"] > 0 and p["recent"] for p in plays)  # the walk covered real play history, on both apps
    assert {lbl.split()[0] for lbl, body in bodies if lbl.endswith(" game 200") and "play" in body} == {"lan", "remote"}
    abouts = [body for lbl, body in bodies if lbl.endswith(" about 200")]
    assert {lbl.split()[0] for lbl, _ in bodies if lbl.endswith(" about 200")} == {"lan", "remote"}
    described = [a["description"] for a in abouts if a["description"]]
    assert described and all("Stored at on this device." in d for d in described)  # the planted path is gone
    assert any(a["images"] for a in abouts) and any(a["genres"] for a in abouts)
    assert any(body.get("boards") == [] and body.get("genres") for lbl, body in bodies if "facets" in lbl)
    assert leaks(bodies, needles) == []
    data_dir = str(core.settings.data_dir)
    assert leaks(bodies, [data_dir, str(core.art.uploads_dir), "uploads/", f"{METROID}.png"]) == []
    assert any("art_url" in body for _, body in bodies if isinstance(body, dict))
    # a variant label is part of a file name: never a folder of any synced path
    folders = {
        seg for (rel,) in core.db._conn.execute("SELECT rel_path FROM device_media") for seg in rel.split("/")[:-1]
    }
    labels = [v["label"] for _, body in bodies for v in variants_in(body)]
    assert "Europe 000620" in labels and "Disc 2" in labels
    assert [(label, f) for label in labels for f in folders if f.casefold() in label.casefold() or "/" in label] == []


def variants_in(value: Any) -> Iterator[dict[str, Any]]:
    """Every entry of every `variants` list in a decoded JSON value."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "variants" and isinstance(item, list):
                yield from (v for v in item if isinstance(v, dict))
            else:
                yield from variants_in(item)
    elif isinstance(value, list):
        for item in value:
            yield from variants_in(item)
