import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from cartridge.core import Core
from cartridge.db import Database
from cartridge.ids import game_id
from cartridge.sim.fake_zaparoo import tiny_png
from cartridge.sim.harness import Simulation
from cartridge.web.common import SECURITY_HEADERS, read_routes
from cartridge.web.lan import LAN_WRITE_ROUTES
from cartridge.web.remote import build_remote_app
from tests.helpers import W, jwt_header, make_verifier, scope, token, wait_for

pytestmark = pytest.mark.anyio

SONIC = game_id("Genesis", "Sonic the Hedgehog (USA, Europe).md")


@pytest.fixture
async def remote(core: Core) -> AsyncIterator[httpx.AsyncClient]:
    app = build_remote_app(core, make_verifier())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://games.example.com") as client:
        yield client


async def sse_frames(app: Any, headers: list[tuple[bytes, bytes]], count: int = 3) -> list[str]:
    """The first ``count`` non-ping SSE frames, read at the ASGI level (httpx buffers streaming bodies)."""
    chunks: asyncio.Queue[bytes] = asyncio.Queue()
    inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.body":
            chunks.put_nowait(message.get("body", b""))

    task = asyncio.create_task(app(scope("/api/events", headers), inbox.get, send))
    frames: list[str] = []
    buf = b""
    try:
        while len(frames) < count:
            while b"\n\n" not in buf:
                buf += await asyncio.wait_for(chunks.get(), 5)
            raw, _, buf = buf.partition(b"\n\n")
            if not raw.startswith(b":"):
                frames.append(raw.decode())
    finally:
        inbox.put_nowait({"type": "http.disconnect"})
        await asyncio.wait_for(task, 5)
    return frames


def write_body() -> bytes:
    body = {"device": "family-room", "game": SONIC, "replace": False, "request_id": str(uuid.uuid4())}
    return json.dumps(body).encode()


@pytest.mark.parametrize(("method", "path"), LAN_WRITE_ROUTES)
async def test_every_write_route_404s(remote: httpx.AsyncClient, sim: Simulation, method: str, path: str) -> None:
    before = [len(d.fake.received) for d in sim.devices]
    headers = {**jwt_header(), "Content-Type": "application/json", "X-Cartridge": "1"}
    r = await remote.request(method, path.format(name="family-room", id=SONIC), content=write_body(), headers=headers)
    assert r.status_code == 404 and r.json()["code"] == "not_found"
    assert [len(d.fake.received) for d in sim.devices] == before


async def test_no_jwt_forbidden(remote: httpx.AsyncClient) -> None:
    for path in ("/api/games", "/api/config", "/", "/api/events", "/nope"):
        r = await remote.get(path)
        assert r.status_code == 403 and r.json()["code"] == "forbidden", path


@pytest.mark.parametrize("bad", [{"aud": "other"}, {"exp_in": -120}], ids=["aud", "expired"])
async def test_bad_jwt_forbidden(remote: httpx.AsyncClient, bad: dict[str, Any]) -> None:
    r = await remote.get("/api/games", headers=jwt_header(**bad))
    assert r.status_code == 403 and r.json()["code"] == "forbidden"


async def test_forbidden_carries_security_headers(remote: httpx.AsyncClient) -> None:
    r = await remote.get("/api/games")
    assert r.status_code == 403
    assert r.headers["content-security-policy"] == SECURITY_HEADERS["Content-Security-Policy"]
    assert r.headers["x-content-type-options"] == "nosniff"


async def test_valid_jwt_reads(remote: httpx.AsyncClient) -> None:
    r = await remote.get("/api/games", headers=jwt_header())
    assert r.status_code == 200 and r.json()["total"] > 0
    assert r.headers["content-security-policy"] == SECURITY_HEADERS["Content-Security-Policy"]


async def test_config_is_remote_mode(remote: httpx.AsyncClient) -> None:
    r = await remote.get("/api/config", headers=jwt_header())
    assert r.json()["mode"] == "remote"


async def test_healthz_needs_no_jwt(remote: httpx.AsyncClient) -> None:
    r = await remote.get("/healthz")
    assert r.status_code == 200 and r.json() == {"status": "ok"}


async def test_healthz_never_reports_a_commit(core: Core, release_tree: Path) -> None:
    """The remote /healthz is answered before Access, so it says nothing more, even with a COMMIT (spec 9.4)."""
    (release_tree / "COMMIT").write_text("0123456789abcdef0123456789abcdef01234567\nexample/cartridge\n")
    app = build_remote_app(core, make_verifier())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://games.example.com") as client:
        assert (await client.get("/healthz")).json() == {"status": "ok"}
        assert (await client.get("/healthz", headers=jwt_header())).json() == {"status": "ok"}
        core.db.close()
        r = await client.get("/healthz")
    assert r.status_code == 503 and r.json() == {"status": "not_ready"}


async def test_healthz_not_ready(core: Core) -> None:
    real = core.db
    real.close()
    core.db = Database.memory()
    core.db.close()  # a closed handle: ping() reports not ready
    app = build_remote_app(core, make_verifier())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://x") as client:
        r = await client.get("/healthz")
    assert r.status_code == 503 and r.json() == {"status": "not_ready"}
    core.db = Database.memory()  # the fixture's teardown closes it again


def test_remote_routes_are_read_only() -> None:
    """Structural: nothing in the remote route list can write, whatever a future edit adds."""
    routes = read_routes(None, "remote")  # type: ignore[arg-type]  # building routes touches no core
    mounts = [r for r in routes if isinstance(r, Mount)]
    assert len(mounts) == 1 and mounts[0].path == "/static" and isinstance(mounts[0].app, StaticFiles)
    for route in routes:
        if isinstance(route, Mount):
            continue
        assert isinstance(route, Route), f"unexpected route type {type(route).__name__}"
        assert route.methods is not None and route.methods <= {"GET", "HEAD"}, route.path
    assert not [r for r in routes if getattr(r, "path", "") == "/healthz"]


async def test_forwarded_headers_and_any_host_are_fine(remote: httpx.AsyncClient) -> None:
    headers = {**jwt_header(), "cf-connecting-ip": "198.51.100.7", "X-Forwarded-For": "198.51.100.7"}
    r = await remote.get("/api/games", headers={**headers, "Host": "evil.example.net"})
    assert r.status_code == 200


async def test_sse_uses_remote_pool(core: Core, monkeypatch: pytest.MonkeyPatch) -> None:
    modes: list[str] = []
    subscribe = core.hub.subscribe

    def spy(mode: Any) -> Any:
        modes.append(mode)
        return subscribe(mode)

    monkeypatch.setattr(core.hub, "subscribe", spy)
    app = build_remote_app(core, make_verifier())
    headers = [(b"host", b"games.example.com"), (b"cf-access-jwt-assertion", token().encode())]
    frames = await sse_frames(app, headers, 1)
    assert frames[0].startswith("event: hello") and modes == ["remote"]


async def test_random_game_is_served_read_only(remote: httpx.AsyncClient) -> None:
    r = await remote.get("/api/games/random", params={"system": "Genesis"}, headers=jwt_header())
    assert r.status_code == 200 and r.json()["system_id"] == "Genesis"
    listed = (await remote.get("/api/games", params={"system": "Genesis", "limit": 500}, headers=jwt_header())).json()
    assert r.json() in listed["games"]
    r = await remote.get("/api/games/random", params={"q": "no such game anywhere"}, headers=jwt_header())
    assert r.status_code == 404 and r.json()["code"] == "no_match" and set(r.json()) == {"code", "message"}
    assert (await remote.get("/api/games/random")).status_code == 403  # behind Access like every route
    assert (await remote.post("/api/games/random", headers=jwt_header())).status_code in (404, 405)


async def test_stats_and_continue_are_read_only_routes(remote: httpx.AsyncClient) -> None:
    for path in ("/api/stats", "/api/continue"):
        assert (await remote.get(path)).status_code == 403  # Access first
        r = await remote.get(path, headers=jwt_header())
        assert r.status_code == 200, path
        for method in ("POST", "PUT", "DELETE"):
            blocked = await remote.request(method, path, content=b"{}", headers=jwt_header())
            assert blocked.status_code == 405, (method, path)
    stats = (await remote.get("/api/stats", params={"period": "all"}, headers=jwt_header())).json()
    assert stats["totals"]["sessions"] == 5 and stats["most_time"][0]["title"] == "Super Metroid"
    assert [g["title"] for g in (await remote.get("/api/continue", headers=jwt_header())).json()][0] == "Contra"
    bad = await remote.get("/api/stats", params={"period": "1y"}, headers=jwt_header())
    assert bad.status_code == 400
    # The library block is there, the same for every period, and it is the LAN app's answer.
    blocks = [
        (await remote.get("/api/stats", params={"period": p}, headers=jwt_header())).json()["library"]
        for p in ("7d", "30d", "all")
    ]
    assert blocks[0] == blocks[1] == blocks[2] == stats["library"]
    assert blocks[0]["totals"]["games"] > 0 and [s["games"] for s in blocks[0]["systems"]][0] > 0


async def test_remote_has_the_same_ribbon(core: Core, lan: httpx.AsyncClient, remote: httpx.AsyncClient) -> None:
    core.catalog.ribbon = ("genesis", "snes")
    systems = (await remote.get("/api/systems", headers=jwt_header())).json()
    assert [(s["id"], s["pinned"]) for s in systems] == [("Genesis", True), ("SNES", True), ("NES", False)]
    assert systems == (await lan.get("/api/systems")).json()
    pinned = (await remote.get("/api/games", params={"pinned": "1", "limit": 500}, headers=jwt_header())).json()
    assert pinned == (await lan.get("/api/games", params={"pinned": "1", "limit": 500})).json()
    assert {g["system_id"] for g in pinned["games"]} == {"Genesis", "SNES"}
    random = await remote.get("/api/games/random", params={"pinned": "1"}, headers=jwt_header())
    assert random.status_code == 200 and random.json()["system_id"] in {"Genesis", "SNES"}


async def test_remote_shows_the_ribbon_chosen_on_the_lan_and_cannot_change_it(
    core: Core, lan: httpx.AsyncClient, remote: httpx.AsyncClient
) -> None:
    put = await lan.put("/api/ribbon", content=json.dumps({"systems": ["snes", "nes"]}), headers=W)
    assert put.status_code == 200
    systems = (await remote.get("/api/systems", headers=jwt_header())).json()
    assert [(s["id"], s["pinned"]) for s in systems] == [("SNES", True), ("NES", True), ("Genesis", False)]
    config = (await remote.get("/api/config", headers=jwt_header())).json()
    assert config["mode"] == "remote" and config["ribbon_stored"] is True
    for method in ("PUT", "DELETE"):  # the remote app has no such route (every LAN write route is also covered above)
        r = await remote.request(method, "/api/ribbon", content=b'{"systems": []}', headers={**jwt_header(), **W})
        assert r.status_code == 404 and r.json()["code"] == "not_found"
    assert core.catalog.ribbon == ("snes", "nes")


async def test_remote_browsers_get_the_ribbon_event(core: Core, lan: httpx.AsyncClient) -> None:
    app = build_remote_app(core, make_verifier())
    inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    frames: list[bytes] = []

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.body":
            frames.append(message.get("body", b""))

    headers = [(b"host", b"games.example.com"), (b"cf-access-jwt-assertion", token().encode())]
    task = asyncio.create_task(app(scope("/api/events", headers), inbox.get, send))
    await wait_for(lambda: core.hub.client_count("remote") == 1)
    await lan.put("/api/ribbon", content=json.dumps({"systems": ["SNES"]}), headers=W)
    await wait_for(lambda: b"event: ribbon\ndata: {}\n\n" in b"".join(frames))
    inbox.put_nowait({"type": "http.disconnect"})
    await asyncio.wait_for(task, 5)


async def test_a_game_carries_its_play_history_on_the_remote_app_too(remote: httpx.AsyncClient) -> None:
    assert (await remote.get(f"/api/games/{SONIC}")).status_code == 403  # Access first
    game = (await remote.get(f"/api/games/{SONIC}", headers=jwt_header())).json()
    assert (game["play"]["sessions"], game["play"]["total_seconds"]) == (3, 2400)
    assert game["play"]["last_device"] == {"name": "family-room", "label": "Family Room"}
    listed = (await remote.get("/api/games", params={"limit": 500}, headers=jwt_header())).json()["games"]
    assert listed and all("play" not in g for g in listed)
    for method in ("POST", "PUT", "DELETE"):
        blocked = await remote.request(method, f"/api/games/{SONIC}", content=b"{}", headers=jwt_header())
        assert blocked.status_code == 405


async def test_remote_shows_uploaded_covers_but_cannot_change_them(remote: httpx.AsyncClient, core: Core) -> None:
    core.art.store_upload(SONIC, tiny_png() + b"mine", "image/png")  # uploaded on the LAN
    game = (await remote.get(f"/api/games/{SONIC}", headers=jwt_header())).json()
    assert game["art_url"].startswith(f"/art/{SONIC}?v=") and game["variants"][0]["uploaded_cover"] is True
    art = await remote.get(game["art_url"], headers=jwt_header())
    assert art.status_code == 200 and art.content == tiny_png() + b"mine"
    assert art.headers["x-content-type-options"] == "nosniff"
    headers = {**jwt_header(), "Content-Type": "image/png", "X-Cartridge": "1"}
    for method in ("PUT", "DELETE", "POST"):
        r = await remote.request(method, f"/api/games/{SONIC}/art", content=tiny_png(), headers=headers)
        assert r.status_code in (404, 405), method
    assert (await remote.put(f"/art/{SONIC}", content=tiny_png(), headers=headers)).status_code == 405
    row = core.db.art(SONIC)
    assert row is not None and row.source == "upload"
    assert (core.art.uploads_dir / f"{SONIC[:2]}/{SONIC}.png").read_bytes() == tiny_png() + b"mine"


async def test_remote_takes_the_played_filter_like_the_lan_app(
    lan: httpx.AsyncClient, remote: httpx.AsyncClient
) -> None:
    for value in ("yes", "no"):
        params = {"played": value, "limit": 500}
        got = (await remote.get("/api/games", params=params, headers=jwt_header())).json()
        assert got == (await lan.get("/api/games", params=params)).json() and got["total"] > 0
        random = await remote.get("/api/games/random", params={"played": value}, headers=jwt_header())
        assert random.status_code == 200 and random.json() in got["games"]
    played = {
        g["title"]
        for g in (await remote.get("/api/games", params={"played": "yes"}, headers=jwt_header())).json()["games"]
    }
    assert "Super Metroid" in played
    bad = await remote.get("/api/games", params={"played": "maybe"}, headers=jwt_header())
    assert bad.status_code == 400 and bad.json()["code"] == "bad_request"
    assert (await remote.get("/api/games", params={"played": "yes"})).status_code == 403  # behind Access as ever


async def test_remote_shows_ratings_and_cannot_change_them(
    core: Core, lan: httpx.AsyncClient, remote: httpx.AsyncClient
) -> None:
    assert core.catalog.set_rating(SONIC, 4.5)
    game = (await remote.get(f"/api/games/{SONIC}", headers=jwt_header())).json()
    assert game["rating"] == 4.5 and game == (await lan.get(f"/api/games/{SONIC}")).json()
    listed = (await remote.get("/api/games", params={"limit": 500}, headers=jwt_header())).json()["games"]
    assert {g["id"]: g["rating"] for g in listed}[SONIC] == 4.5
    stats = (await remote.get("/api/stats", params={"period": "all"}, headers=jwt_header())).json()["ratings"]
    assert stats["rated"] == 1 and stats["average"] == 4.5 and stats["top"][0]["game"] == SONIC
    headers = {**jwt_header(), "Content-Type": "application/json", "X-Cartridge": "1"}
    for method in ("PUT", "DELETE"):
        r = await remote.request(method, f"/api/games/{SONIC}/rating", content=b'{"stars": 1}', headers=headers)
        assert r.status_code in (404, 405)
    assert (await remote.get(f"/api/games/{SONIC}", headers=jwt_header())).json()["rating"] == 4.5
