import asyncio
import dataclasses
import json
import logging
import re
import socket
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest

from cartridge.art import MAX_BYTES, UPLOAD_BURST, UPLOAD_PER_SECOND
from cartridge.catalog import Catalog
from cartridge.config import load_devices, load_settings
from cartridge.core import Core
from cartridge.db import HistoryRow
from cartridge.ids import game_id
from cartridge.ratelimit import TokenBucket
from cartridge.registry import DeviceRegistry
from cartridge.sim.fake_zaparoo import tiny_png
from cartridge.sim.harness import Simulation
from cartridge.web.common import SECURITY_HEADERS
from cartridge.web.lan import LAN_WRITE_ROUTES, build_lan_app, default_lan_hosts
from tests.conftest import family, office
from tests.helpers import W, wait_for

pytestmark = pytest.mark.anyio

SONIC = game_id("Genesis", "Sonic the Hedgehog (USA, Europe).md")
METROID = game_id("SNES", "Super Metroid (USA).sfc")
METROID_EUROPE = game_id("SNES", "Super Metroid (Europe).sfc")
FAMILY_ONLY = game_id("NES", "Family Only Quest (USA).nes")
HOSTS = frozenset({"cartridge.local"})


def launch_body(**over: Any) -> dict[str, Any]:
    body: dict[str, Any] = {"device": "family-room", "game": SONIC, "replace": False, "request_id": str(uuid.uuid4())}
    return {**body, **over}


# -- guards ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "header",
    [
        "Forwarded",
        "X-Forwarded-For",
        "X-Forwarded-Host",
        "X-Forwarded-Proto",
        "X-Real-IP",
        "True-Client-IP",
        "CF-Connecting-IP",
        "CF-Ray",
        "Via",
    ],
)
async def test_forwarded_headers_refused(lan: httpx.AsyncClient, header: str) -> None:
    r = await lan.get("/api/devices", headers={header: "198.51.100.7"})
    assert r.status_code == 403 and r.json()["code"] == "bad_request"
    assert set(r.json()) == {"code", "message"}


async def test_host_not_allowed(lan: httpx.AsyncClient) -> None:
    for host in ("evil.example.com", "cartridge.local.evil.example.com"):
        r = await lan.get("/api/devices", headers={"Host": host})
        assert r.status_code == 403 and r.json()["code"] == "bad_request"


async def test_missing_host_header_refused(core: Core) -> None:
    app = build_lan_app(core, HOSTS)
    status, _, _ = await raw_request(app, "GET", "/api/devices", headers=[])
    assert status == 403


@pytest.mark.parametrize("host", ["192.0.2.5:8770", "CARTRIDGE.LOCAL", "[::1]:8770", "cartridge.local:80"])
async def test_host_variants_allowed(core: Core, host: str) -> None:
    app = build_lan_app(core, frozenset({"cartridge.local", "192.0.2.5", "::1"}))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://x") as client:
        r = await client.get("/api/devices", headers={"Host": host})
    assert r.status_code == 200


@pytest.mark.parametrize("host", ["::1", "[::1", "cartridge.local:abc", "cartridge.local:80:80", ""])
async def test_host_malformed_refused(core: Core, host: str) -> None:
    app = build_lan_app(core, frozenset({"cartridge.local", "::1"}))
    status, _, _ = await raw_request(app, "GET", "/api/devices", headers=[(b"host", host.encode())])
    assert status == 403


async def test_write_guards(lan: httpx.AsyncClient) -> None:
    body = json.dumps(launch_body())
    cases: list[dict[str, str]] = [
        {"Content-Type": "application/json"},  # no X-Cartridge
        {**W, "Origin": "http://evil.example.com"},
        {**W, "Origin": "null"},
        {**W, "Origin": "http://cartridge.local@evil.example.com"},
        {**W, "Origin": "http://cartridge.local/path"},
        {**W, "Origin": "ftp://cartridge.local"},
        {"X-Cartridge": "1", "Content-Type": "application/x-www-form-urlencoded"},
        {"X-Cartridge": "1", "Content-Type": "text/plain"},
        {"X-Cartridge": "1"},
        {**W, "X-Cartridge": "0"},
    ]
    for headers in cases:
        r = await lan.post("/api/launch", content=body, headers=headers)
        assert r.status_code == 403, headers
        assert r.json()["code"] == "bad_request"


async def test_matching_origin_passes(lan: httpx.AsyncClient) -> None:
    for origin in ("http://cartridge.local", "https://CARTRIDGE.local:8770"):
        body = json.dumps(launch_body(replace=True))
        r = await lan.post("/api/launch", content=body, headers={**W, "Origin": origin})
        assert r.status_code == 200, origin


async def test_json_content_type_with_charset_passes(lan: httpx.AsyncClient) -> None:
    headers = {**W, "Content-Type": "Application/JSON; charset=utf-8"}
    r = await lan.post("/api/favorites/" + SONIC, headers=headers)
    assert r.status_code == 200


def test_default_lan_hosts() -> None:
    wild = default_lan_hosts("0.0.0.0")
    assert {"localhost", "127.0.0.1", "::1", socket.gethostname().lower()} <= wild
    assert "192.0.2.9" in default_lan_hosts("192.0.2.9")
    assert "192.0.2.9" not in wild
    assert "localhost" in default_lan_hosts("::")


# -- error shape ----------------------------------------------------------------------------------


async def test_unknown_route_and_method_use_json(lan: httpx.AsyncClient) -> None:
    r = await lan.get("/nope")
    assert r.status_code == 404 and r.json()["code"] == "not_found"
    r = await lan.get("/static/nope.js")
    assert r.status_code == 404 and r.json()["code"] == "not_found"
    r = await lan.put("/api/devices", headers=W)
    assert r.status_code == 405 and r.json()["code"] == "method_not_allowed"
    assert r.headers["content-type"].startswith("application/json")


async def test_unhandled_exception_is_clean_500(core: Core, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom() -> list[Any]:
        raise RuntimeError("secret /media/fat/path")

    monkeypatch.setattr(core.catalog, "systems", boom)
    app = build_lan_app(core, HOSTS)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://cartridge.local") as client:
        r = await client.get("/api/systems")
    assert r.status_code == 500
    assert r.json() == {"code": "internal", "message": "Something went wrong; see the server log."}
    assert "secret" not in r.text and r.headers["x-content-type-options"] == "nosniff"


# -- launch ---------------------------------------------------------------------------------------


async def test_launch_body_schema(lan: httpx.AsyncClient, sim: Simulation) -> None:
    def calls() -> int:
        return len(family(sim).fake.received) + len(office(sim).fake.received)

    good = launch_body()
    bad_bodies: list[bytes] = [
        json.dumps({k: v for k, v in good.items() if k != "device"}).encode(),
        json.dumps({**good, "extra": 1}).encode(),
        json.dumps({**good, "replace": "yes"}).encode(),
        json.dumps({**good, "replace": 1}).encode(),
        json.dumps({**good, "request_id": "not-a-uuid"}).encode(),
        json.dumps({**good, "request_id": 5}).encode(),
        json.dumps({**good, "device": ["family-room"]}).encode(),
        json.dumps({**good, "game": None}).encode(),
        b"not json",
        b"",
        b"[]",
        b'"str"',
        b"\xff\xfe",
    ]
    before = calls()
    for content in bad_bodies:
        r = await lan.post("/api/launch", content=content, headers=W)
        assert r.status_code == 400 and r.json()["code"] == "bad_request", content
    assert calls() == before


async def test_oversized_body_refused(lan: httpx.AsyncClient) -> None:
    r = await lan.post("/api/launch", content=b" " * 100_000 + b"{}", headers=W)
    assert r.status_code == 400 and r.json()["code"] == "bad_request"


async def test_launch_end_to_end(lan: httpx.AsyncClient, sim: Simulation) -> None:
    body = launch_body()
    r = await lan.post("/api/launch", content=json.dumps(body), headers=W)
    assert r.status_code == 200
    assert r.json() == {"device": "family-room", "game": SONIC, "started": True}
    assert "run" in family(sim).fake.methods


async def test_launch_a_version_that_is_not_the_tile(lan: httpx.AsyncClient, sim: Simulation, core: Core) -> None:
    body = launch_body(game=METROID_EUROPE)
    r = await lan.post("/api/launch", content=json.dumps(body), headers=W)
    assert r.status_code == 200 and r.json() == {"device": "family-room", "game": METROID_EUROPE, "started": True}
    fake = family(sim).fake
    assert fake.active is not None and fake.active["zapScript"] == "SNES/Super Metroid (Europe).sfc"
    await wait_for(lambda: core.registry.status("family-room").now_playing is not None)
    devices = {d["name"]: d for d in (await lan.get("/api/devices")).json()}
    assert devices["family-room"]["now_playing"]["game"] == METROID_EUROPE
    # the version is checked like any game: Europe isn't on office, though the tile is
    r = await lan.post("/api/launch", content=json.dumps(launch_body(device="office", game=METROID_EUROPE)), headers=W)
    assert r.status_code == 409 and r.json()["code"] == "not_on_device"
    assert office(sim).fake.methods.count("run") == 0


async def test_launch_playing_conflict_payload(lan: httpx.AsyncClient, sim: Simulation, core: Core) -> None:
    fake = family(sim).fake
    media = next(m for m in fake.media if m["name"] == "Super Metroid")
    await fake.play(media["mediaId"])
    await wait_for(lambda: core.registry.status("family-room").now_playing is not None)
    r = await lan.post("/api/launch", content=json.dumps(launch_body()), headers=W)
    assert r.status_code == 409
    j = r.json()
    assert j["code"] == "playing" and j["now_playing"]["title"] == "Super Metroid"
    assert j["now_playing"]["game"] == METROID


async def test_launch_unknown_game_and_device(lan: httpx.AsyncClient) -> None:
    r = await lan.post("/api/launch", content=json.dumps(launch_body(game="../etc")), headers=W)
    assert r.status_code == 404 and r.json()["code"] == "unknown_game"
    r = await lan.post("/api/launch", content=json.dumps(launch_body(device="nope")), headers=W)
    assert r.status_code == 404 and r.json()["code"] == "unknown_device"


async def test_rate_limited_launch_sets_retry_after(lan: httpx.AsyncClient) -> None:
    last = None
    for _ in range(6):
        last = await lan.post("/api/launch", content=json.dumps(launch_body(replace=True)), headers=W)
        if last.status_code == 429:
            break
    assert last is not None and last.status_code == 429 and last.json()["code"] == "rate_limited"
    assert int(last.headers["retry-after"]) >= 1


# -- headers --------------------------------------------------------------------------------------


async def test_no_cors_headers_anywhere(lan: httpx.AsyncClient) -> None:
    responses = [
        await lan.get("/api/devices"),
        await lan.get("/nope"),
        await lan.post("/api/launch", content=json.dumps(launch_body()), headers=W),
        await lan.options("/api/launch", headers={"Origin": "http://cartridge.local"}),
        await lan.options("/api/launch", headers={**W, "Access-Control-Request-Method": "POST"}),
    ]
    for r in responses:
        assert not [h for h in r.headers if h.lower().startswith("access-control-")]


async def test_security_headers(lan: httpx.AsyncClient) -> None:
    assert SECURITY_HEADERS["Content-Security-Policy"] == "default-src 'self'; img-src 'self' data:; connect-src 'self'"
    for path in ("/", "/api/devices", "/nope", "/healthz", "/static/index.html"):
        r = await lan.get(path)
        assert r.headers["content-security-policy"] == "default-src 'self'; img-src 'self' data:; connect-src 'self'"
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["referrer-policy"] == "no-referrer"


async def test_index_and_static(lan: httpx.AsyncClient) -> None:
    r = await lan.get("/")
    assert r.status_code == 200 and "<title>Cartridge</title>" in r.text
    assert r.headers["content-type"].startswith("text/html")
    # CSP forbids inline code: scripts must be external (`src=`), and there is no <style> or style="".
    assert not re.search(r"<script(?![^>]*\bsrc=)", r.text)
    assert "<style" not in r.text and " style=" not in r.text
    assert (await lan.get("/static/index.html")).status_code == 200


# -- read routes ----------------------------------------------------------------------------------


async def test_config_and_devices(lan: httpx.AsyncClient) -> None:
    assert (await lan.get("/api/config")).json() == {
        "mode": "lan",
        "version": "0.1.0",
        "devices_configured": 2,
        "synced": True,
        "ribbon_stored": False,
    }
    devices = (await lan.get("/api/devices")).json()
    assert [d["name"] for d in devices] == ["family-room", "office"]
    d = devices[0]
    assert set(d) == {
        "name", "label", "model", "platform", "state", "message",
        "version", "now_playing", "last_launched", "sync",
    }  # fmt: skip
    assert d["state"] == "online" and d["now_playing"] is None and d["sync"]["status"] == "ok"
    assert set(d["sync"]) == {"running", "status", "finished_at", "last_good_at", "error", "seen", "added", "missing"}


async def test_devices_include_misconfigured(core: Core, tmp_path: Path) -> None:
    path = tmp_path / "bad.yaml"
    path.write_text("devices:\n  - name: den\n    label: Den\n", encoding="utf-8")
    reg = DeviceRegistry(load_devices(path))
    broken = dataclasses.replace(core, registry=reg, catalog=Catalog(core.db, reg, core.hub))
    app = build_lan_app(broken, HOSTS)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://cartridge.local") as client:
        devices = (await client.get("/api/devices")).json()
    assert len(devices) == 1
    assert devices[0]["name"] == "den" and devices[0]["state"] == "misconfigured"
    assert devices[0]["message"] == "Den: host must be an IP address or a hostname."
    assert devices[0]["now_playing"] is None and devices[0]["sync"] is None


async def test_games_accepts_a_misconfigured_device(core: Core, sim: Simulation, tmp_path: Path) -> None:
    path = tmp_path / "mixed.yaml"
    path.write_text(
        sim.devices_yaml() + "- {name: cabinet, label: Cabinet, host: 192.0.2.15, platform: retropie}\n",
        encoding="utf-8",
    )
    reg = DeviceRegistry(load_devices(path))
    assert reg.target("cabinet") is None and reg.info("cabinet") is not None
    mixed = dataclasses.replace(core, registry=reg, catalog=Catalog(core.db, reg, core.hub))
    app = build_lan_app(mixed, HOSTS)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://cartridge.local") as client:
        r = await client.get("/api/games", params={"device": "cabinet"})
        assert r.status_code == 200 and r.json()["games"] == [] and r.json()["total"] == 0
        r = await client.get("/api/games", params={"device": "cabinet", "only_device": "0", "limit": 500})
        assert r.status_code == 200 and r.json()["total"] > 0
        assert (await client.get("/api/games", params={"device": "nope"})).status_code == 404


async def test_systems_and_recent(lan: httpx.AsyncClient) -> None:
    systems = (await lan.get("/api/systems")).json()
    assert systems and set(systems[0]) == {
        "id",
        "name",
        "manufacturer",
        "game_count",
        "pinned",
        "icon_url",
        "icon_uploaded",
    }
    # The core fixture's Background has ingested each device's history, as `serve` does at startup.
    recent = (await lan.get("/api/recent")).json()
    assert [r["title"] for r in recent] == ["Contra", "Super Metroid", "Sonic the Hedgehog"]


async def test_games_api(lan: httpx.AsyncClient) -> None:
    page = (await lan.get("/api/games", params={"limit": 2})).json()
    assert set(page) == {"games", "total", "offset"} and len(page["games"]) == 2 and page["total"] > 2
    nxt = (await lan.get("/api/games", params={"limit": 2, "offset": 2})).json()
    assert nxt["offset"] == 2 and {g["id"] for g in nxt["games"]}.isdisjoint(g["id"] for g in page["games"])

    everything = (await lan.get("/api/games", params={"limit": 500})).json()
    by_title = {g["title"]: g for g in everything["games"]}
    assert set(by_title["Family Only Quest"]) == {
        "id",
        "title",
        "system_id",
        "system_name",
        "favorite",
        "devices",
        "variants",
        "art_url",
        "rating",
    }
    avail = by_title["Family Only Quest"]["devices"]
    assert avail["family-room"] == {"available": True, "reason": None}
    assert avail["office"] == {"available": False, "reason": "not_on_device"}

    office_page = (await lan.get("/api/games", params={"device": "office", "limit": 500})).json()
    assert "Family Only Quest" not in [g["title"] for g in office_page["games"]]
    all_page = (await lan.get("/api/games", params={"device": "office", "only_device": "0", "limit": 500})).json()
    assert "Family Only Quest" in [g["title"] for g in all_page["games"]]

    r = await lan.get("/api/games", params={"device": "nope"})
    assert r.status_code == 404 and r.json()["code"] == "unknown_device"
    for params in ({"limit": 0}, {"limit": 501}, {"limit": "x"}, {"offset": -1}, {"favorites": "maybe"}):
        r = await lan.get("/api/games", params=params)
        assert r.status_code == 400 and r.json()["code"] == "bad_request", params


@pytest.mark.parametrize("q", ['"', "*", "AND", "c:", "NEAR(", "'", "-", '"a" OR', "a*b"])
async def test_search_api_survives_syntax(lan: httpx.AsyncClient, q: str) -> None:
    r = await lan.get("/api/games", params={"q": q})
    assert r.status_code == 200 and "games" in r.json()


async def test_games_list_one_tile_per_game_with_its_versions(lan: httpx.AsyncClient) -> None:
    games = (await lan.get("/api/games", params={"limit": 500})).json()["games"]
    metroids = [g for g in games if g["title"] == "Super Metroid"]
    assert len(metroids) == 1
    metroid = metroids[0]
    assert metroid["id"] == METROID and metroid["devices"]["office"] == {"available": True, "reason": None}
    assert metroid["variants"] == [
        {
            "id": METROID,
            "label": "USA",
            "favorite": False,
            "devices": {
                "family-room": {"available": True, "reason": None},
                "office": {"available": True, "reason": None},
            },
            "art_url": f"/art/{METROID}",
            "uploaded_cover": False,
        },
        {
            "id": METROID_EUROPE,
            "label": "Europe",
            "favorite": False,
            "devices": {
                "family-room": {"available": True, "reason": None},
                "office": {"available": False, "reason": "not_on_device"},
            },
            "art_url": f"/art/{METROID_EUROPE}",
            "uploaded_cover": False,
        },
    ]
    sonic = next(g for g in games if g["id"] == SONIC)
    assert [v["id"] for v in sonic["variants"]] == [SONIC]  # one version: one entry


async def test_game_detail_from_any_version(lan: httpx.AsyncClient) -> None:
    listed = next(g for g in (await lan.get("/api/games", params={"q": "metroid"})).json()["games"])
    for gid in (METROID, METROID_EUROPE):
        r = await lan.get(f"/api/games/{gid}")
        assert r.status_code == 200 and {k: v for k, v in r.json().items() if k != "play"} == listed
    r = await lan.post(f"/api/favorites/{METROID_EUROPE}", content=b"{}", headers=W)
    assert r.status_code == 200
    detail = (await lan.get(f"/api/games/{METROID}")).json()
    assert detail["favorite"] is True and [v["favorite"] for v in detail["variants"]] == [False, True]
    favorites = (await lan.get("/api/games", params={"favorites": "1"})).json()
    assert [g["id"] for g in favorites["games"]] == [METROID]


async def test_game_detail(lan: httpx.AsyncClient) -> None:
    r = await lan.get(f"/api/games/{SONIC}")
    assert r.status_code == 200 and r.json()["id"] == SONIC
    for bad, code in (("aaaaaaaaaaaaaaaa", "unknown_game"), ("short", "unknown_game"), ("..%2f..%2fetc", "not_found")):
        r = await lan.get(f"/api/games/{bad}")
        assert r.status_code == 404 and r.json()["code"] == code, bad


async def test_stray_key_error_is_a_500_not_a_404(core: Core, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(item: Any) -> Any:
        raise KeyError("bug")

    monkeypatch.setattr("cartridge.web.common.game_detail_dto", broken)
    app = build_lan_app(core, HOSTS)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://cartridge.local") as client:
        r = await client.get(f"/api/games/{SONIC}")
    assert r.status_code == 500 and r.json()["code"] == "internal"


async def test_no_paths_in_any_response(lan: httpx.AsyncClient) -> None:
    text = ""
    for path in ("/api/devices", "/api/games?limit=500", "/api/systems", "/api/recent", "/api/config"):
        text += (await lan.get(path)).text
    for word in ("media_ref", "rel_path", "abs_path", "/media/fat", "127.0.0.1", "mediaId"):
        assert word not in text


async def test_healthz(lan: httpx.AsyncClient) -> None:
    r = await lan.get("/healthz")
    assert r.status_code == 200 and r.json() == {"status": "ok"}
    assert (await lan.post("/healthz", headers=W)).status_code == 405


async def test_healthz_not_ready_when_db_closed(lan: httpx.AsyncClient, core: Core) -> None:
    core.db.close()
    r = await lan.get("/healthz")
    assert r.status_code == 503 and r.json() == {"status": "not_ready"}


SHA = "0123456789abcdef0123456789abcdef01234567"


async def healthz_in(core: Core, host: str = "cartridge.local") -> httpx.Response:
    """GET /healthz on a LAN app built now, so it finds COMMIT from the current interpreter prefix."""
    app = build_lan_app(core, HOSTS)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=f"http://{host}") as client:
        return await client.get("/healthz")


async def test_healthz_reports_the_release_commit(core: Core, release_tree: Path) -> None:
    (release_tree / "COMMIT").write_text(f"{SHA}\nexample/cartridge\n")
    r = await healthz_in(core)
    assert r.status_code == 200 and r.json() == {"status": "ok", "commit": SHA}


async def test_healthz_reads_commit_on_every_request(core: Core, release_tree: Path) -> None:
    app = build_lan_app(core, HOSTS)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://cartridge.local") as client:
        assert "commit" not in (await client.get("/healthz")).json()
        (release_tree / "COMMIT").write_text(f"{SHA}\n")
        assert (await client.get("/healthz")).json()["commit"] == SHA
        other = "f" * 40
        (release_tree / "COMMIT").write_text(f"{other}\nexample/cartridge\n")
        assert (await client.get("/healthz")).json()["commit"] == other


async def test_healthz_without_commit_file(core: Core, release_tree: Path) -> None:
    r = await healthz_in(core)
    assert r.status_code == 200 and r.json() == {"status": "ok"}


@pytest.mark.parametrize(
    "content",
    [
        b"",
        SHA[:7].encode() + b"\n",  # short SHAs aren't reported
        SHA.upper().encode() + b"\n",
        SHA.encode() + b"0\n",
        b"\n" + SHA.encode() + b"\n",
        b" " + SHA.encode() + b"\n",
        SHA.encode() + b"\r\n",
        b"\xff" * 40 + b"\n",
        SHA.encode() + b"\n" + b"x" * 1024,  # oversized: the wrong file
    ],
)
async def test_healthz_ignores_malformed_commit(core: Core, release_tree: Path, content: bytes) -> None:
    (release_tree / "COMMIT").write_bytes(content)
    r = await healthz_in(core)
    assert r.status_code == 200 and r.json() == {"status": "ok"}


async def test_healthz_ignores_a_commit_directory(core: Core, release_tree: Path) -> None:
    (release_tree / "COMMIT").mkdir()
    r = await healthz_in(core)
    assert r.status_code == 200 and r.json() == {"status": "ok"}


async def test_healthz_not_ready_still_reports_commit(core: Core, release_tree: Path) -> None:
    (release_tree / "COMMIT").write_text(f"{SHA}\nexample/cartridge\n")
    core.db.close()
    r = await healthz_in(core)
    assert r.status_code == 503 and r.json() == {"status": "not_ready", "commit": SHA}


@pytest.mark.parametrize("bind", [None, "0.0.0.0:8770", "[::]:8770", "127.0.0.1:8770", "192.0.2.5:8771"])
async def test_loopback_host_passes_default_lan_hosts(core: Core, bind: str | None) -> None:
    """ha-deploy calls http://127.0.0.1:<port>/healthz directly; the default allow-list must let it in."""
    settings = load_settings({"REMOTE_ENABLED": "0", **({"LAN_BIND": bind} if bind else {})})
    assert settings.lan_hosts is None
    assert settings.lan_bind[0] in ("0.0.0.0", "::", "127.0.0.1", "192.0.2.5")
    app = build_lan_app(core, default_lan_hosts(settings.lan_bind[0]))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://x") as client:
        r = await client.get("/healthz", headers={"Host": f"127.0.0.1:{settings.lan_bind[1]}"})
    assert r.status_code == 200 and r.json()["status"] == "ok"


# -- writes ---------------------------------------------------------------------------------------


async def test_favorites_toggle(lan: httpx.AsyncClient) -> None:
    r = await lan.post(f"/api/favorites/{SONIC}", headers=W)
    assert r.status_code == 200 and r.json() == {"game": SONIC, "favorite": True}
    assert (await lan.get(f"/api/games/{SONIC}")).json()["favorite"] is True
    favs = (await lan.get("/api/games", params={"favorites": "1"})).json()
    assert [g["id"] for g in favs["games"]] == [SONIC]
    r = await lan.post(f"/api/favorites/{SONIC}", content="{}", headers=W)
    assert r.status_code == 200
    r = await lan.delete(f"/api/favorites/{SONIC}", headers=W)
    assert r.status_code == 200 and r.json() == {"game": SONIC, "favorite": False}
    for bad in ("aaaaaaaaaaaaaaaa", "nope"):
        r = await lan.post(f"/api/favorites/{bad}", headers=W)
        assert r.status_code == 404 and r.json()["code"] == "unknown_game"


async def test_no_body_routes_reject_content(lan: httpx.AsyncClient) -> None:
    for content in ('{"a": 1}', "[]", "nope"):
        r = await lan.post(f"/api/favorites/{SONIC}", content=content, headers=W)
        assert r.status_code == 400 and r.json()["code"] == "bad_request"


async def test_sync_now_202_then_429(lan: httpx.AsyncClient, core: Core) -> None:
    r = await lan.post("/api/devices/office/sync", headers=W)
    assert r.status_code == 202 and r.json() == {"device": "office", "started": True}
    await wait_for(lambda: not core.catalog.sync_running("office"))
    await asyncio.sleep(0)
    r = await lan.post("/api/devices/office/sync", headers=W)
    assert r.status_code == 429 and r.json()["code"] == "rate_limited"
    assert int(r.headers["retry-after"]) >= 1
    r = await lan.post("/api/devices/nope/sync", headers=W)
    assert r.status_code == 404 and r.json()["code"] == "unknown_device"


async def test_menu_route(lan: httpx.AsyncClient, sim: Simulation) -> None:
    r = await lan.post("/api/devices/family-room/menu", headers=W)
    assert r.status_code == 200 and r.json() == {"device": "family-room", "stopped": True}
    assert "stop" in family(sim).fake.methods
    r = await lan.post("/api/devices/nope/menu", headers=W)
    assert r.status_code == 404 and r.json()["code"] == "unknown_device"


def test_write_route_table() -> None:
    assert ("POST", "/api/launch") in LAN_WRITE_ROUTES
    assert ("DELETE", "/api/favorites/{id}") in LAN_WRITE_ROUTES
    assert ("PUT", "/api/games/{id}/art") in LAN_WRITE_ROUTES
    assert ("DELETE", "/api/games/{id}/art") in LAN_WRITE_ROUTES
    assert ("PUT", "/api/ribbon") in LAN_WRITE_ROUTES
    assert ("DELETE", "/api/ribbon") in LAN_WRITE_ROUTES
    assert ("PUT", "/api/systems/{id}/icon") in LAN_WRITE_ROUTES
    assert ("DELETE", "/api/systems/{id}/icon") in LAN_WRITE_ROUTES
    assert ("PUT", "/api/games/{id}/rating") in LAN_WRITE_ROUTES
    assert ("DELETE", "/api/games/{id}/rating") in LAN_WRITE_ROUTES
    assert len(LAN_WRITE_ROUTES) == 13


# -- art ------------------------------------------------------------------------------------------


async def test_art_route(lan: httpx.AsyncClient) -> None:
    r = await lan.get(f"/art/{METROID}")
    assert r.status_code == 200 and r.headers["etag"].startswith('"')
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["cache-control"] in ("public, max-age=604800", "public, max-age=3600")
    again = await lan.get(f"/art/{METROID}", headers={"If-None-Match": r.headers["etag"]})
    assert again.status_code == 304 and again.content == b"" and again.headers["etag"] == r.headers["etag"]
    assert (
        await lan.get(f"/art/{METROID}", headers={"If-None-Match": '"other", W/' + r.headers["etag"]})
    ).status_code == 304
    assert (await lan.get(f"/art/{METROID}", headers={"If-None-Match": '"other"'})).status_code == 200
    for bad in ("..%2f..%2fetc", "aaaaaaaaaaaaaaaa", "x"):
        miss = await lan.get(f"/art/{bad}")
        assert miss.status_code == 404


async def test_placeholder_cache_is_short(lan: httpx.AsyncClient) -> None:
    r = await lan.get(f"/art/{FAMILY_ONLY}")
    assert r.status_code == 200 and r.headers["content-type"].startswith("image/")
    assert r.headers["cache-control"] == "public, max-age=3600"


async def test_transient_placeholder_is_not_cached(core: Core, lan: httpx.AsyncClient) -> None:
    async def unsure(game_id: str, system_id: str) -> str:
        return "unknown"

    core.db._conn.execute("DELETE FROM art")  # no recorded miss for any game
    core.art._from_device = unsure  # type: ignore[method-assign]
    core.art._from_libretro = unsure  # type: ignore[method-assign]
    r = await lan.get(f"/art/{FAMILY_ONLY}")
    assert r.status_code == 200 and r.headers["content-type"].startswith("image/svg")
    assert r.headers["cache-control"] == "no-cache" and r.headers["etag"]
    assert core.db.art(FAMILY_ONLY) is None  # nothing was recorded
    again = await lan.get(f"/art/{FAMILY_ONLY}", headers={"If-None-Match": r.headers["etag"]})
    assert again.status_code == 304 and again.headers["cache-control"] == "no-cache"


# -- SSE ------------------------------------------------------------------------------------------


class Stream:
    """Drives the ASGI app directly: httpx's transport buffers streaming bodies."""

    def __init__(self, app: Any, path: str = "/api/events") -> None:
        self.status: int | None = None
        self.headers: dict[str, str] = {}
        self._buf = b""
        self._chunks: asyncio.Queue[bytes] = asyncio.Queue()
        self._inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._started = asyncio.Event()
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": [(b"host", b"cartridge.local")],
            "client": ("192.0.2.50", 5000),
            "server": ("cartridge.local", 80),
        }
        self.task = asyncio.create_task(app(scope, self._inbox.get, self._send))

    async def _send(self, message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            self.status = message["status"]
            self.headers = {k.decode().lower(): v.decode() for k, v in message["headers"]}
            self._started.set()
        elif message["type"] == "http.response.body":
            self._chunks.put_nowait(message.get("body", b""))

    async def started(self) -> int:
        await asyncio.wait_for(self._started.wait(), 5)
        assert self.status is not None
        return self.status

    async def frame(self, timeout: float = 5) -> str:
        while b"\n\n" not in self._buf:
            self._buf += await asyncio.wait_for(self._chunks.get(), timeout)
        raw, _, self._buf = self._buf.partition(b"\n\n")
        return raw.decode()

    async def event(self) -> tuple[str, Any]:
        while True:
            text = await self.frame()
            if text.startswith(":"):
                continue
            name, data = text.split("\n", 1)
            assert name.startswith("event: ") and data.startswith("data: ")
            return name.removeprefix("event: "), json.loads(data.removeprefix("data: "))

    def body(self) -> bytes:
        out = b""
        while not self._chunks.empty():
            out += self._chunks.get_nowait()
        return out

    async def close(self) -> None:
        self._inbox.put_nowait({"type": "http.disconnect"})
        await asyncio.wait_for(self.task, 5)


async def raw_request(
    app: Any, method: str, path: str, headers: list[tuple[bytes, bytes]]
) -> tuple[int, dict[str, str], bytes]:
    out: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        out.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": headers,
        "client": ("192.0.2.50", 5000),
        "server": ("cartridge.local", 80),
    }
    await app(scope, receive, send)
    start = next(m for m in out if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in out if m["type"] == "http.response.body")
    return start["status"], {k.decode().lower(): v.decode() for k, v in start["headers"]}, body


async def test_sse_stream(core: Core, sim: Simulation) -> None:
    app = build_lan_app(core, HOSTS)
    s = Stream(app)
    assert await s.started() == 200
    assert s.headers["content-type"].startswith("text/event-stream") and s.headers["cache-control"] == "no-store"
    assert s.headers["content-security-policy"]
    name, data = await s.event()
    assert name == "hello" and [d["name"] for d in data] == ["family-room", "office"]
    assert core.hub.client_count("lan") == 1

    fake = family(sim).fake
    media = next(m for m in fake.media if m["name"] == "Super Metroid")
    await fake.play(media["mediaId"])
    seen: dict[str, Any] = {}
    for _ in range(10):
        name, data = await s.event()
        if name == "device" and data["now_playing"] is not None:
            seen = data
            break
    assert seen["name"] == "family-room" and seen["now_playing"]["title"] == "Super Metroid"
    assert "label" in seen and "sync" in seen
    await s.close()
    assert core.hub.client_count("lan") == 0


async def test_sse_other_events_and_ping(core: Core) -> None:
    app = build_lan_app(core, HOSTS, ping_seconds=0.05)
    s = Stream(app)
    await s.started()
    assert (await s.event())[0] == "hello"
    assert await s.frame() == ": ping"
    core.hub.publish({"type": "sync.finished", "device": "office", "status": "ok", "added": 2, "missing": 0})
    assert await s.event() == ("sync.finished", {"device": "office", "status": "ok", "added": 2, "missing": 0})
    await s.close()


async def test_sse_ends_when_hub_closes(core: Core) -> None:
    s = Stream(build_lan_app(core, HOSTS))
    await s.started()
    await s.event()
    core.hub.close()
    await asyncio.wait_for(s.task, 5)


async def test_sse_client_limit(core: Core) -> None:
    core.hub.max_clients = 2
    app = build_lan_app(core, HOSTS)
    a, b = Stream(app), Stream(app)
    for s in (a, b):
        await s.started()
        assert (await s.event())[0] == "hello"
    assert core.hub.client_count("lan") == 2

    third = Stream(app)
    assert await third.started() == 503
    await asyncio.wait_for(third.task, 5)
    assert json.loads(third.body())["code"] == "too_many_clients"

    await a.close()
    assert core.hub.client_count("lan") == 1
    fourth = Stream(app)
    assert await fourth.started() == 200
    assert (await fourth.event())[0] == "hello"
    await fourth.close()
    await b.close()
    assert core.hub.client_count("lan") == 0


async def test_sse_events_are_mapped_and_filtered(core: Core) -> None:
    s = Stream(build_lan_app(core, HOSTS))
    await s.started()
    await s.event()
    core.hub.publish({"type": "mystery", "device": "office", "secret": "/media/fat/x"})
    core.hub.publish({"type": "sync.started", "device": "office"})
    core.hub.publish({"type": "sync.finished", "device": "office", "status": "ok", "error": "/media/fat/x"})
    assert await s.event() == ("sync.started", {"device": "office", "status": None, "added": None, "missing": None})
    # Only the whitelisted fields reach the browser; the stray "error" is dropped, absent counts are None.
    assert await s.event() == ("sync.finished", {"device": "office", "status": "ok", "added": None, "missing": None})
    await s.close()


# -- guard hardening ------------------------------------------------------------------------------


def write_url(path: str) -> str:
    return path.format(name="family-room", id=SONIC)


@pytest.mark.parametrize(("method", "path"), LAN_WRITE_ROUTES)
async def test_every_write_route_is_guarded(lan: httpx.AsyncClient, method: str, path: str) -> None:
    url = write_url(path)
    bad_headers = [
        {"Content-Type": "application/json"},
        {**W, "Origin": "http://evil.example.com"},
        {"X-Cartridge": "1", "Content-Type": "application/x-www-form-urlencoded"},
    ]
    for headers in bad_headers:
        r = await lan.request(method, url, content=b"{}", headers=headers)
        assert r.status_code == 403 and r.json()["code"] == "bad_request", headers
    get = await lan.get(url)
    assert get.status_code == 405 and get.json()["code"] == "method_not_allowed"


@pytest.mark.parametrize(
    "extra",
    [(b"host", b"cartridge.local"), (b"origin", b"http://cartridge.local"), (b"x-cartridge", b"1")],
)
async def test_duplicate_guard_headers_refused(core: Core, extra: tuple[bytes, bytes]) -> None:
    app = build_lan_app(core, HOSTS)
    headers = [
        (b"host", b"cartridge.local"),
        (b"content-type", b"application/json"),
        (b"x-cartridge", b"1"),
        (b"origin", b"http://cartridge.local"),
        extra,
    ]
    status, _, body = await raw_request(app, "POST", f"/api/favorites/{SONIC}", headers=headers)
    assert status == 403 and json.loads(body)["code"] == "bad_request"


async def test_request_id_must_be_canonical(lan: httpx.AsyncClient, core: Core) -> None:
    raw = uuid.uuid4()
    for rid in (f"--{raw.hex}--", raw.hex, f"{{{raw}}}", f"urn:uuid:{raw}"):
        r = await lan.post("/api/launch", content=json.dumps(launch_body(request_id=rid)), headers=W)
        assert r.status_code == 400 and r.json()["code"] == "bad_request", rid
    r = await lan.post("/api/launch", content=json.dumps(launch_body(request_id=str(raw).upper())), headers=W)
    assert r.status_code == 200
    assert str(raw) in core.launcher._seen  # passed on in lowercase


# -- GET /api/games/random (spec 7.4) -------------------------------------------------------------------


async def test_random_game_is_a_list_tile_that_passes_the_list_filter(lan: httpx.AsyncClient) -> None:
    listed = (await lan.get("/api/games", params={"system": "SNES", "limit": 500})).json()["games"]
    assert listed
    seen = set()
    for _ in range(200):  # enough that missing a tile of a handful is a one in a billion chance
        r = await lan.get("/api/games/random", params={"system": "SNES"})
        assert r.status_code == 200
        game = r.json()
        assert game in listed  # the list's DTO, byte for byte
        assert game["system_id"] == "SNES"
        seen.add(game["id"])
    assert seen == {g["id"] for g in listed}


async def test_random_game_takes_search_favorites_and_device_like_the_list(lan: httpx.AsyncClient) -> None:
    r = await lan.get("/api/games/random", params={"q": "contra"})
    assert r.status_code == 200 and r.json()["title"] == "Contra"
    r = await lan.get("/api/games/random", params={"favorites": "1"})
    assert r.status_code == 404 and r.json()["code"] == "no_match"
    assert (await lan.post(f"/api/favorites/{METROID}", content=b"{}", headers=W)).status_code == 200
    r = await lan.get("/api/games/random", params={"favorites": "1"})
    assert r.status_code == 200 and r.json()["id"] == METROID
    for _ in range(15):  # a game only family-room has is never picked for office
        r = await lan.get("/api/games/random", params={"device": "office"})
        assert r.json()["title"] != "Family Only Quest"
        assert r.json()["devices"]["office"]["available"] is True
    r = await lan.get("/api/games/random", params={"device": "family-room", "q": "family only"})
    assert r.status_code == 200 and r.json()["title"] == "Family Only Quest"
    r = await lan.get("/api/games/random", params={"device": "office", "q": "family only"})
    assert r.status_code == 404
    r = await lan.get("/api/games/random", params={"device": "office", "q": "family only", "only_device": "0"})
    assert r.status_code == 200


async def test_random_game_is_playable_on_the_device_that_was_named(lan: httpx.AsyncClient) -> None:
    # Gunstar Heroes is on office, but office has no Genesis core: listed (dimmed), never picked.
    listed = (await lan.get("/api/games", params={"device": "office", "system": "Genesis"})).json()
    assert any(g["title"] == "Gunstar Heroes" for g in listed["games"])
    r = await lan.get("/api/games/random", params={"device": "office", "system": "Genesis"})
    assert r.status_code == 404 and r.json()["code"] == "no_match"
    r = await lan.get("/api/games/random", params={"device": "family-room", "system": "Genesis"})
    assert r.status_code == 200 and r.json()["devices"]["family-room"]["available"] is True


async def test_random_game_errors_are_api_errors(lan: httpx.AsyncClient) -> None:
    r = await lan.get("/api/games/random", params={"q": "no such game anywhere"})
    assert r.status_code == 404 and set(r.json()) == {"code", "message"} and r.json()["code"] == "no_match"
    assert "Try another" in r.json()["message"]
    r = await lan.get("/api/games/random", params={"device": "nope"})
    assert r.status_code == 404 and r.json()["code"] == "unknown_device"
    r = await lan.get("/api/games/random", params={"favorites": "maybe"})
    assert r.status_code == 400 and r.json()["code"] == "bad_request"
    assert (await lan.post("/api/games/random", headers=W)).status_code in (404, 405)


async def test_random_game_makes_no_device_call_and_changes_nothing(lan: httpx.AsyncClient, sim: Simulation) -> None:
    before = (await lan.get("/api/games", params={"limit": 500})).json()
    calls = [list(d.fake.methods) for d in sim.devices]
    for _ in range(5):
        assert (await lan.get("/api/games/random", params={"device": "family-room"})).status_code == 200
    assert (await lan.get("/api/games", params={"limit": 500})).json() == before
    assert [list(d.fake.methods) for d in sim.devices] == calls


# -- play stats (spec 10) -------------------------------------------------------------------------


async def test_stats_over_each_period(lan: httpx.AsyncClient, core: Core) -> None:
    # The simulated devices' sessions are from November 2026: only all time reaches them.
    everything = (await lan.get("/api/stats", params={"period": "all"})).json()
    assert set(everything) == {
        "period",
        "totals",
        "most_time",
        "most_sessions",
        "systems",
        "devices",
        "recent",
        "library",
        "ratings",
    }
    assert everything["period"] == "all"
    assert everything["totals"] == {"seconds": 2700 + 600 + 1500 + 300 + 1200, "sessions": 5, "games": 3}
    assert [g["title"] for g in everything["most_time"]] == ["Super Metroid", "Sonic the Hedgehog", "Contra"]
    assert [g["title"] for g in everything["most_sessions"]][0] == "Sonic the Hedgehog"
    top = everything["most_time"][0]
    assert set(top) == {"game", "last_game", "title", "system_id", "system_name", "seconds", "sessions", "last_played"}
    assert top["game"] == METROID == top["last_game"]
    assert [(d["name"], d["label"]) for d in everything["devices"]] == [
        ("family-room", "Family Room"),
        ("office", "Office"),
    ]
    assert {s["id"] for s in everything["systems"]} == {"SNES", "Genesis", "NES"}
    assert len(everything["recent"]) == 5 and everything["recent"][0]["title"] == "Contra"

    assert (await lan.get("/api/stats")).json()["totals"]["sessions"] == 0  # 30 days by default
    core.db.upsert_history(
        "office", [HistoryRow("office", core.catalog._stamp(), METROID, "SNES", "Super Metroid", 120, None, None)], "x"
    )
    week = (await lan.get("/api/stats", params={"period": "7d"})).json()
    assert week["totals"] == {"seconds": 120, "sessions": 1, "games": 1}
    assert week["recent"][0]["ended_at"] is None  # a session still running


async def test_stats_library_block_is_the_whole_library_for_every_period(lan: httpx.AsyncClient, core: Core) -> None:
    blocks = [(await lan.get("/api/stats", params={"period": p})).json()["library"] for p in ("7d", "30d", "all")]
    assert blocks[0] == blocks[1] == blocks[2]  # the period does not change it
    lib = blocks[0]
    # The two simulated devices: Super Metroid has two versions on one of them; each has one game the other lacks.
    assert lib["totals"] == {"systems": 3, "games": 7, "versions": 8, "favorites": 0, "played": 3, "never_played": 4}
    assert [(s["id"], s["games"], s["versions"], s["played"]) for s in lib["systems"]] == [
        ("SNES", 3, 4, 1),
        ("Genesis", 2, 2, 1),
        ("NES", 2, 2, 1),
    ]
    assert [(d["name"], d["games"], d["only_here"]) for d in lib["devices"]] == [
        ("family-room", 6, 1),
        ("office", 6, 1),
    ]
    assert set(lib) == {"totals", "systems", "devices", "covers"}
    assert set(lib["totals"]) == {"systems", "games", "versions", "favorites", "played", "never_played"}
    assert lib["totals"]["played"] + lib["totals"]["never_played"] == lib["totals"]["games"]
    assert all(set(s) == {"id", "name", "icon_url", "games", "versions", "played", "favorites"} for s in lib["systems"])
    assert [s["games"] for s in lib["systems"]] == sorted((s["games"] for s in lib["systems"]), reverse=True)
    assert sum(s["games"] for s in lib["systems"]) == lib["totals"]["games"]
    assert lib["totals"]["systems"] == len(lib["systems"])
    assert lib["totals"]["versions"] >= lib["totals"]["games"]
    assert [(d["name"], d["label"]) for d in lib["devices"]] == [("family-room", "Family Room"), ("office", "Office")]
    assert all(set(d) == {"name", "label", "games", "only_here", "last_good_sync_at"} for d in lib["devices"])
    assert all(d["last_good_sync_at"] for d in lib["devices"])
    assert set(lib["covers"]) == {"uploaded", "found", "generated", "not_looked_up"}
    assert sum(lib["covers"].values()) == lib["totals"]["games"]
    # It agrees with the other routes: the systems list and the grid.
    listed = {s["id"]: s["game_count"] for s in (await lan.get("/api/systems")).json()}
    assert {s["id"]: s["games"] for s in lib["systems"]} == listed
    grid = (await lan.get("/api/games", params={"limit": 500})).json()["total"]
    assert grid == lib["totals"]["games"]
    played = (await lan.get("/api/games", params={"played": "yes", "limit": 500})).json()["total"]
    assert played == lib["totals"]["played"]
    # And it moves with the library: a favorite.
    metroid = next(g for g in (await lan.get("/api/games", params={"q": "metroid"})).json()["games"])["id"]
    core.catalog.set_favorite(metroid, True)
    again = (await lan.get("/api/stats")).json()["library"]
    assert again["totals"]["favorites"] == lib["totals"]["favorites"] + 1


async def test_stats_refuses_an_unknown_period(lan: httpx.AsyncClient) -> None:
    for period in ("1y", "", "7", "ALL"):
        r = await lan.get("/api/stats", params={"period": period})
        assert r.status_code == 400 and r.json()["code"] == "bad_request"


async def test_continue_row(lan: httpx.AsyncClient) -> None:
    row = (await lan.get("/api/continue")).json()
    assert [g["title"] for g in row] == ["Contra", "Super Metroid", "Sonic the Hedgehog"]
    assert all(g["game"] for g in row)


# -- the ribbon (spec 7.1, 10) ----------------------------------------------------------------------------


async def test_systems_and_games_are_unchanged_with_no_ribbon(lan: httpx.AsyncClient) -> None:
    systems = (await lan.get("/api/systems")).json()
    assert [s["id"] for s in systems] == ["Genesis", "NES", "SNES"] and all(s["pinned"] is True for s in systems)
    everything = (await lan.get("/api/games", params={"limit": 500})).json()
    assert (await lan.get("/api/games", params={"limit": 500, "pinned": "1"})).json() == everything


async def test_ribbon_systems_come_first_in_the_configured_order(core: Core, lan: httpx.AsyncClient) -> None:
    core.catalog.ribbon = ("snes", "bogus", "genesis")
    systems = (await lan.get("/api/systems")).json()
    assert [(s["id"], s["pinned"]) for s in systems] == [("SNES", True), ("Genesis", True), ("NES", False)]
    assert set(systems[0]) == {
        "id",
        "name",
        "manufacturer",
        "game_count",
        "pinned",
        "icon_url",
        "icon_uploaded",
    }


async def test_games_pinned_limits_the_list_and_search_still_finds_the_rest(core: Core, lan: httpx.AsyncClient) -> None:
    core.catalog.ribbon = ("snes", "genesis")
    everything = (await lan.get("/api/games", params={"limit": 500})).json()
    pinned = (await lan.get("/api/games", params={"limit": 500, "pinned": "1"})).json()
    assert 0 < pinned["total"] < everything["total"]
    assert {g["system_id"] for g in pinned["games"]} == {"SNES", "Genesis"}
    assert (await lan.get("/api/games", params={"pinned": "0", "limit": 500})).json() == everything
    found = (await lan.get("/api/games", params={"q": "family only"})).json()  # the search does not send pinned
    assert [g["title"] for g in found["games"]] == ["Family Only Quest"]
    nes = (await lan.get("/api/games", params={"system": "NES", "pinned": "1"})).json()
    assert nes["games"] == [] and nes["total"] == 0
    assert (await lan.get("/api/games", params={"pinned": "maybe"})).status_code == 400


async def test_random_game_honors_pinned(core: Core, lan: httpx.AsyncClient) -> None:
    core.catalog.ribbon = ("snes",)
    seen = set()
    for _ in range(60):
        r = await lan.get("/api/games/random", params={"pinned": "1"})
        assert r.status_code == 200
        seen.add(r.json()["system_id"])
    assert seen == {"SNES"}
    r = await lan.get("/api/games/random", params={"pinned": "1", "system": "NES"})
    assert r.status_code == 404 and r.json()["code"] == "no_match"
    unpinned = {(await lan.get("/api/games/random")).json()["system_id"] for _ in range(80)}
    assert unpinned > {"SNES"}


# -- choosing the ribbon from the browser (spec 9.5, 9.6, 10) -----------------------------------------------


def ids(systems: list[dict[str, Any]], *, pinned: bool = True) -> list[str]:
    return [s["id"] for s in systems if s["pinned"] is pinned]


async def test_put_ribbon_stores_the_choice_and_applies_it_at_once(core: Core, lan: httpx.AsyncClient) -> None:
    assert (await lan.get("/api/config")).json()["ribbon_stored"] is False
    r = await lan.put("/api/ribbon", content=json.dumps({"systems": ["snes", "Genesis"]}), headers=W)
    assert r.status_code == 200 and r.json() == {
        "systems": ["SNES", "Genesis"],
        "stored": True,
    }  # as the catalog spells them
    systems = (await lan.get("/api/systems")).json()
    assert ids(systems) == ["SNES", "Genesis"] and ids(systems, pinned=False) == ["NES"]  # no restart, no reload
    pinned = (await lan.get("/api/games", params={"pinned": "1", "limit": 500})).json()
    assert {g["system_id"] for g in pinned["games"]} == {"SNES", "Genesis"}
    assert (await lan.get("/api/config")).json()["ribbon_stored"] is True
    assert core.db.get_setting("ribbon") == ["SNES", "Genesis"]
    r = await lan.put("/api/ribbon", content=json.dumps({"systems": ["NES"]}), headers=W)  # replaces
    assert r.status_code == 200 and ids((await lan.get("/api/systems")).json()) == ["NES"]


async def test_an_empty_ribbon_is_valid_and_means_every_system(core: Core, lan: httpx.AsyncClient) -> None:
    core.catalog.ribbon = ("snes",)  # whatever the file said, the stored empty one wins
    r = await lan.put("/api/ribbon", content=json.dumps({"systems": []}), headers=W)
    assert r.status_code == 200 and r.json() == {"systems": [], "stored": True}
    assert ids((await lan.get("/api/systems")).json()) == ["Genesis", "NES", "SNES"]
    assert (await lan.get("/api/config")).json()["ribbon_stored"] is True


async def test_delete_ribbon_goes_back_to_the_configured_one(core: Core, lan: httpx.AsyncClient) -> None:
    core.catalog._configured_ribbon = ("nes",)
    await lan.put("/api/ribbon", content=json.dumps({"systems": ["SNES"]}), headers=W)
    assert ids((await lan.get("/api/systems")).json()) == ["SNES"]
    r = await lan.request("DELETE", "/api/ribbon", content=b"{}", headers=W)
    assert r.status_code == 200 and r.json() == {"stored": False}
    assert ids((await lan.get("/api/systems")).json()) == ["NES"]
    assert (await lan.get("/api/config")).json()["ribbon_stored"] is False
    assert core.db.get_setting("ribbon") is None
    again = await lan.request("DELETE", "/api/ribbon", content=b"{}", headers=W)
    assert again.status_code == 404 and again.json()["code"] == "no_ribbon"
    assert set(again.json()) == {"code", "message"}


async def test_delete_ribbon_takes_no_body(lan: httpx.AsyncClient) -> None:
    await lan.put("/api/ribbon", content=json.dumps({"systems": ["SNES"]}), headers=W)
    r = await lan.request("DELETE", "/api/ribbon", content=b'{"systems": []}', headers=W)
    assert r.status_code == 400 and r.json()["code"] == "bad_request"


@pytest.mark.parametrize(
    ("body", "status", "code"),
    [
        (b"not json", 400, "bad_request"),
        (b"[]", 400, "bad_request"),
        (b"{}", 400, "bad_request"),
        (b'{"systems": ["SNES"], "extra": 1}', 400, "bad_request"),
        (b'{"system": ["SNES"]}', 400, "bad_request"),
        (b'{"systems": "SNES"}', 400, "bad_request"),
        (b'{"systems": null}', 400, "bad_request"),
        (b'{"systems": ["SNES", 3]}', 400, "bad_request"),
        (b'{"systems": ["Saturn"]}', 400, "unknown_system"),
        (b'{"systems": ["SNES", ""]}', 400, "unknown_system"),
        (b'{"systems": ["snes", "SNES"]}', 400, "duplicate_system"),
        (b'{"systems": ["NES", "SNES", "nes"]}', 400, "duplicate_system"),
    ],
)
async def test_put_ribbon_refusals(core: Core, lan: httpx.AsyncClient, body: bytes, status: int, code: str) -> None:
    r = await lan.put("/api/ribbon", content=body, headers=W)
    assert (r.status_code, r.json()["code"]) == (status, code)
    assert set(r.json()) == {"code", "message"} and r.json()["message"].endswith(".")
    assert core.db.get_setting("ribbon") is None  # a refusal stores nothing


async def test_put_ribbon_refuses_more_than_200_ids_and_too_large_a_body(core: Core, lan: httpx.AsyncClient) -> None:
    many = [f"S{n}" for n in range(201)]
    r = await lan.put("/api/ribbon", content=json.dumps({"systems": many}), headers=W)
    assert (r.status_code, r.json()["code"]) == (400, "too_many_systems")  # before any id is looked up
    huge = await lan.put("/api/ribbon", content=json.dumps({"systems": ["x" * 100] * 400}), headers=W)
    assert huge.status_code == 400 and huge.json()["code"] == "bad_request"
    assert core.db.get_setting("ribbon") is None


async def test_the_unknown_system_message_does_not_echo_a_long_or_odd_value(lan: httpx.AsyncClient) -> None:
    for given in ("x" * 60, "bad\x07id"):
        r = await lan.put("/api/ribbon", content=json.dumps({"systems": [given]}), headers=W)
        assert r.json()["code"] == "unknown_system" and given not in r.json()["message"]
    r = await lan.put("/api/ribbon", content=json.dumps({"systems": ["Saturn"]}), headers=W)
    assert "'Saturn'" in r.json()["message"]


async def test_ribbon_writes_share_a_rate_limit(core: Core, lan: httpx.AsyncClient) -> None:
    now = [0.0]
    core.settings_writes = TokenBucket(10, 1 / 5, clock=lambda: now[0])
    for n in range(10):
        r = await lan.put("/api/ribbon", content=json.dumps({"systems": ["SNES"] if n % 2 else ["NES"]}), headers=W)
        assert r.status_code == 200, n
    limited = await lan.put("/api/ribbon", content=json.dumps({"systems": ["SNES"]}), headers=W)
    assert limited.status_code == 429 and limited.json()["code"] == "rate_limited"
    assert int(limited.headers["retry-after"]) >= 1 and "wait" in limited.json()["message"]
    assert (await lan.request("DELETE", "/api/ribbon", content=b"{}", headers=W)).status_code == 429  # the same bucket
    assert core.db.get_setting("ribbon") == ["SNES"]  # the refused write changed nothing (the tenth was SNES)
    now[0] += 5.0  # one token back
    assert (await lan.request("DELETE", "/api/ribbon", content=b"{}", headers=W)).status_code == 200


async def test_a_refused_ribbon_still_takes_a_token(core: Core, lan: httpx.AsyncClient) -> None:
    now = [0.0]
    core.settings_writes = TokenBucket(2, 1 / 5, clock=lambda: now[0])
    for _ in range(2):
        assert (await lan.put("/api/ribbon", content=b"{}", headers=W)).status_code == 400
    assert (await lan.put("/api/ribbon", content=json.dumps({"systems": ["SNES"]}), headers=W)).status_code == 429


async def test_ribbon_writes_do_not_use_the_cover_bucket(core: Core, lan: httpx.AsyncClient) -> None:
    core.art.uploads = TokenBucket(1, 1 / 5, clock=lambda: 0.0)
    core.art.uploads.take()
    r = await lan.put("/api/ribbon", content=json.dumps({"systems": ["SNES"]}), headers=W)
    assert r.status_code == 200


async def test_a_ribbon_write_tells_open_browsers_with_one_event_and_no_data(
    core: Core, lan: httpx.AsyncClient
) -> None:
    app = build_lan_app(core, HOSTS)
    s = Stream(app)
    assert await s.started() == 200
    assert (await s.event())[0] == "hello"
    r = await lan.put("/api/ribbon", content=json.dumps({"systems": ["SNES"]}), headers=W)
    assert r.status_code == 200
    assert await s.event() == ("ribbon", {})
    await lan.request("DELETE", "/api/ribbon", content=b"{}", headers=W)
    assert await s.event() == ("ribbon", {})
    refused = await lan.put("/api/ribbon", content=b"{}", headers=W)
    assert refused.status_code == 400
    with pytest.raises(TimeoutError):  # a refusal announces nothing
        await asyncio.wait_for(s.event(), 0.2)
    await s.close()


async def test_ribbon_body_is_never_logged(lan: httpx.AsyncClient, caplog: pytest.LogCaptureFixture) -> None:
    marker = "BODY-MARKER-91c2"
    with caplog.at_level(logging.DEBUG):
        await lan.put("/api/ribbon", content=json.dumps({"systems": [marker]}), headers=W)
        await lan.put("/api/ribbon", content=json.dumps({"systems": ["SNES"], marker: 1}), headers=W)
    assert marker not in caplog.text


async def test_ribbon_routes_refuse_the_other_methods(lan: httpx.AsyncClient) -> None:
    for method in ("GET", "POST", "PATCH"):
        r = await lan.request(method, "/api/ribbon", content=b"{}", headers=W)
        assert r.status_code == 405 and r.json()["code"] == "method_not_allowed", method


# -- a game's play history (spec 10) --------------------------------------------------------------

PLAY_KEYS = {
    "last_played_at",
    "last_device",
    "first_played_at",
    "total_seconds",
    "sessions",
    "by_device",
    "by_version",
    "recent",
    "playing_on",
    "as_of",
}


async def test_one_game_carries_its_play_history_and_the_list_does_not(lan: httpx.AsyncClient) -> None:
    played = (await lan.get(f"/api/games/{SONIC}")).json()
    assert set(played["play"]) == PLAY_KEYS
    play = played["play"]
    assert (play["sessions"], play["total_seconds"]) == (3, 600 + 1500 + 300)
    assert play["last_device"] == {"name": "family-room", "label": "Family Room"}
    assert play["last_played_at"].startswith("2026-11-04T20:00:00")
    assert play["first_played_at"].startswith("2026-10-30T20:00:00")
    assert [(r["seconds"], r["device"]["name"]) for r in play["recent"]] == [
        (600, "family-room"),
        (1500, "family-room"),
        (300, "family-room"),
    ]
    assert set(play["recent"][0]) == {"started_at", "seconds", "device"}
    assert (play["by_device"], play["by_version"], play["playing_on"], play["as_of"]) == ([], [], None, None)

    unplayed = (await lan.get(f"/api/games/{FAMILY_ONLY}")).json()["play"]
    assert (unplayed["sessions"], unplayed["total_seconds"], unplayed["last_played_at"]) == (0, 0, None)
    assert unplayed["recent"] == [] and unplayed["last_device"] is None

    # the list and the random pick answer with the plain tile: a grid page costs what it did
    listed = (await lan.get("/api/games", params={"limit": 500, "show_unavailable": 1})).json()["games"]
    assert listed and all("play" not in g for g in listed)
    assert "play" not in (await lan.get("/api/games/random")).json()
    # any version's id finds the tile's numbers
    assert (await lan.get(f"/api/games/{METROID_EUROPE}")).json()["play"] == (
        await lan.get(f"/api/games/{METROID}")
    ).json()["play"]


async def test_the_play_history_says_when_an_offline_device_may_be_behind(
    lan: httpx.AsyncClient, core: Core, sim: Simulation
) -> None:
    stamp = core.db.history_as_of("office")
    assert stamp is not None
    office(sim).fake.refuse = True
    await wait_for(lambda: not core.registry.status("office").online)
    assert (await lan.get(f"/api/games/{SONIC}")).json()["play"]["as_of"] == stamp  # the office has it too
    assert (await lan.get(f"/api/games/{FAMILY_ONLY}")).json()["play"]["as_of"] is None  # only the family room does


async def test_the_play_history_names_the_device_a_game_is_running_on(
    lan: httpx.AsyncClient, core: Core, sim: Simulation
) -> None:
    media = next(m for m in family(sim).fake.media if m["name"] == "Super Metroid" and "USA" in m["path"])
    await family(sim).fake.play(media["mediaId"])
    await wait_for(lambda: core.registry.status("family-room").now_playing is not None)
    assert (await lan.get(f"/api/games/{METROID}")).json()["play"]["playing_on"] == "family-room"
    assert (await lan.get(f"/api/games/{SONIC}")).json()["play"]["playing_on"] is None


# -- uploaded covers (spec 8.4, 9.5) --------------------------------------------------------------

IMG = {"X-Cartridge": "1"}
CHUNK = 64 * 1024


def cover(content_type: str = "image/png") -> dict[str, str]:
    return {**IMG, "Content-Type": content_type}


def png(marker: bytes = b"") -> bytes:
    return tiny_png() + marker


class Body:
    """A streamed request body (no Content-Length) that counts how much of it the server pulled."""

    def __init__(self, total: int, head: bytes = b"") -> None:
        self.total = total
        self.head = head
        self.sent = 0

    async def __aiter__(self) -> Any:
        if self.head:
            self.sent += len(self.head)
            yield self.head
        while self.sent < self.total:
            self.sent += CHUNK
            yield b"\0" * CHUNK


async def test_upload_and_remove_a_cover(lan: httpx.AsyncClient, core: Core) -> None:
    r = await lan.put(f"/api/games/{METROID_EUROPE}/art", content=png(b"europe"), headers=cover())
    assert r.status_code == 200
    game = r.json()
    assert game["id"] == METROID  # the whole group, so the sheet and the tile both update
    usa, europe = game["variants"]
    assert [usa["uploaded_cover"], europe["uploaded_cover"]] == [False, True]
    assert europe["art_url"].startswith(f"/art/{METROID_EUROPE}?v=")
    version = europe["art_url"].split("?v=")[1]
    assert re.fullmatch(r"[0-9a-f]{8}", version)
    assert game["art_url"] == usa["art_url"] == f"/art/{METROID}?v={version}"  # the tile shows it too
    assert (await lan.get(f"/api/games/{METROID}")).json() == game

    served = await lan.get(europe["art_url"])
    assert served.status_code == 200 and served.content == png(b"europe")
    assert served.headers["content-type"] == "image/png"
    assert served.headers["x-content-type-options"] == "nosniff"
    assert served.headers["cache-control"] == "public, max-age=604800" and served.headers["etag"]
    again = await lan.get(europe["art_url"], headers={"If-None-Match": served.headers["etag"]})
    assert again.status_code == 304
    plain = await lan.get(f"/art/{METROID_EUROPE}")  # a URL that doesn't name the upload is never kept long
    assert plain.content == png(b"europe") and plain.headers["cache-control"] == "no-cache"
    tile = await lan.get(game["art_url"])
    assert tile.content == png(b"europe") and tile.headers["cache-control"] == "public, max-age=604800"

    r = await lan.request("DELETE", f"/api/games/{METROID_EUROPE}/art", content=b"{}", headers=W)
    assert r.status_code == 200
    game = r.json()
    assert [v["uploaded_cover"] for v in game["variants"]] == [False, False]
    assert [v["art_url"] for v in game["variants"]] == [f"/art/{METROID}", f"/art/{METROID_EUROPE}"]
    assert game["art_url"] == f"/art/{METROID}"
    auto = await lan.get(f"/art/{METROID_EUROPE}")
    assert auto.content != png(b"europe")
    assert list(core.art.uploads_dir.rglob("*.png")) == []

    r = await lan.request("DELETE", f"/api/games/{METROID_EUROPE}/art", content=b"{}", headers=W)
    assert r.status_code == 404 and r.json()["code"] == "no_upload"
    assert "no cover of your own" in r.json()["message"]


@pytest.mark.parametrize(
    ("game", "content_type", "body", "status", "code"),
    [
        ("unknown", "image/png", png(), 404, "unknown_game"),
        ("bad-id", "image/png", png(), 404, "unknown_game"),
        ("traversal", "image/png", png(), 403, "bad_request"),  # never reaches the route: no exemption, no JSON
        ("metroid", "image/gif", b"GIF89a\x01\x00\x01\x00", 415, "unsupported_type"),
        (
            "metroid",
            "image/svg+xml",
            b'<svg xmlns="http://www.w3.org/2000/svg"><script/></svg>',
            415,
            "unsupported_type",
        ),
        ("metroid", "image/png", b"\xff\xd8\xff\xe0 a JPEG", 415, "unsupported_type"),  # signature mismatch
        ("metroid", "image/webp", png(), 415, "unsupported_type"),
        ("metroid", "image/png", b'<svg xmlns="http://www.w3.org/2000/svg"/>', 415, "unsupported_type"),
        ("metroid", "image/png", b"", 415, "unsupported_type"),
    ],
)
async def test_upload_refusals(
    lan: httpx.AsyncClient, core: Core, game: str, content_type: str, body: bytes, status: int, code: str
) -> None:
    ids = {"metroid": METROID, "unknown": game_id("SNES", "Nobody Has This.sfc"), "bad-id": "Not-An-Id"}
    gid = {**ids, "traversal": "..%2f..%2fetc"}[game]
    r = await lan.put(f"/api/games/{gid}/art", content=body, headers=cover(content_type))
    assert r.status_code == status and r.json()["code"] == code
    assert set(r.json()) == {"code", "message"}
    assert core.db.art(METROID) is None or core.db.art(METROID).source != "upload"  # type: ignore[union-attr]
    assert not core.art.uploads_dir.exists() or list(core.art.uploads_dir.rglob("*")) == []


async def test_upload_too_long_by_header_is_refused_before_reading(lan: httpx.AsyncClient) -> None:
    body = Body(MAX_BYTES + 1, png())
    headers = {**cover(), "Content-Length": str(MAX_BYTES + 1)}
    r = await lan.put(f"/api/games/{METROID}/art", content=body, headers=headers)
    assert r.status_code == 413 and r.json()["code"] == "too_large" and "5 MB" in r.json()["message"]
    assert body.sent == 0


async def test_upload_too_long_by_stream_is_cut_off_at_the_limit(lan: httpx.AsyncClient, core: Core) -> None:
    body = Body(4 * MAX_BYTES, png())
    r = await lan.put(f"/api/games/{METROID}/art", content=body, headers=cover())
    assert r.status_code == 413 and r.json()["code"] == "too_large"
    assert body.sent <= MAX_BYTES + 2 * CHUNK  # dropped as soon as it passed the limit, not read to the end
    exactly = png() + b"\0" * (MAX_BYTES - len(png()))  # the limit itself is allowed
    assert (await lan.put(f"/api/games/{METROID}/art", content=exactly, headers=cover())).status_code == 200


async def test_upload_checks_run_in_order(lan: httpx.AsyncClient) -> None:
    unknown = game_id("SNES", "Nobody Has This.sfc")
    huge = {"Content-Length": str(MAX_BYTES + 1)}
    cases = [
        (unknown, {**cover("image/gif"), **huge}, 404),  # the game before the type
        (METROID, {**cover("image/gif"), **huge}, 415),  # the type before the declared length
        (METROID, {**cover(), **huge}, 413),  # the declared length before the signature
    ]
    for gid, headers, status in cases:
        body = Body(MAX_BYTES + 1, b"not an image")
        r = await lan.put(f"/api/games/{gid}/art", content=body, headers=headers)
        assert r.status_code == status, headers
        assert body.sent == 0  # none of them read the body


async def test_upload_rate_limit(lan: httpx.AsyncClient, core: Core) -> None:
    core.art.uploads = TokenBucket(capacity=UPLOAD_BURST, rate=UPLOAD_PER_SECOND, clock=lambda: 0.0)
    for _ in range(3):  # refused before the bucket: they cost no token
        assert (await lan.put(f"/api/games/{METROID}/art", content=b"x", headers=cover("image/gif"))).status_code == 415
    for i in range(UPLOAD_BURST):
        r = await lan.put(f"/api/games/{SONIC}/art", content=png(str(i).encode()), headers=cover())
        assert r.status_code == 200, i
    body = Body(MAX_BYTES, png())
    r = await lan.put(f"/api/games/{METROID}/art", content=body, headers=cover())  # one bucket, any game
    assert r.status_code == 429 and r.json()["code"] == "rate_limited"
    assert r.headers["retry-after"] == "5" and "wait 5 s" in r.json()["message"]
    assert body.sent == 0
    assert core.db.art(METROID) is None or core.db.art(METROID).source != "upload"  # type: ignore[union-attr]
    assert (
        await lan.request("DELETE", f"/api/games/{SONIC}/art", content=b"{}", headers=W)
    ).status_code == 200  # not limited


async def test_upload_guards(lan: httpx.AsyncClient) -> None:
    url = f"/api/games/{METROID}/art"
    for headers in (
        {"Content-Type": "image/png"},  # no X-Cartridge
        {**cover(), "Origin": "http://evil.example.com"},
        {**cover(), "Origin": "null"},
        {**IMG, "Content-Type": "application/json"},  # this route takes an image
        {**IMG, "Content-Type": "text/plain"},
        {**IMG, "Content-Type": "multipart/form-data; boundary=x"},
        {**IMG, "Content-Type": "application/x-www-form-urlencoded"},
        IMG,
        {**cover(), "X-Forwarded-For": "198.51.100.7"},
    ):
        r = await lan.put(url, content=png(), headers=headers)
        assert r.status_code == 403 and r.json()["code"] == "bad_request", headers
    # No other write route accepts an image, nor a DELETE of a cover.
    image_routes = {("PUT", "/api/games/{id}/art"), ("PUT", "/api/systems/{id}/icon")}  # the icon one: spec 9.5
    for method, path in [(m, p) for m, p in LAN_WRITE_ROUTES if (m, p) not in image_routes]:
        r = await lan.request(method, write_url(path), content=png(), headers=cover())
        assert r.status_code == 403 and r.json()["code"] == "bad_request", (method, path)
    r = await lan.put(f"/api/games/{METROID}/art/", content=png(), headers=cover())  # near misses get no exemption
    assert r.status_code == 403
    r = await lan.post(url, content=png(), headers=cover())
    assert r.status_code == 403


async def test_upload_body_is_never_logged(lan: httpx.AsyncClient, caplog: pytest.LogCaptureFixture) -> None:
    marker = b"BODY-MARKER-7f3a"
    with caplog.at_level(logging.DEBUG):
        ok = await lan.put(f"/api/games/{METROID}/art", content=png(marker), headers=cover())
        bad = await lan.put(f"/api/games/{METROID}/art", content=b"\xff\xd8\xff" + marker, headers=cover())
        big = await lan.put(f"/api/games/{METROID}/art", content=Body(2 * MAX_BYTES, marker), headers=cover())
    assert (ok.status_code, bad.status_code, big.status_code) == (200, 415, 413)
    assert "BODY-MARKER" not in caplog.text


async def test_upload_ignores_any_file_name_from_the_browser(lan: httpx.AsyncClient, core: Core) -> None:
    headers = {
        **cover("image/jpeg"),
        "Content-Disposition": 'attachment; filename="../../evil.png"',
        "X-File-Name": "../../evil.png",
    }
    r = await lan.put(f"/api/games/{METROID}/art?name=../../evil.png", content=b"\xff\xd8\xff\xe0jpeg", headers=headers)
    assert r.status_code == 200
    data_dir = core.settings.data_dir
    assert [p.relative_to(data_dir).as_posix() for p in (data_dir / "uploads").rglob("*") if p.is_file()] == [
        f"uploads/{METROID[:2]}/{METROID}.jpg"
    ]
    assert not [p for p in data_dir.parent.rglob("*evil*")]
    assert (await lan.get(r.json()["art_url"])).headers["content-type"] == "image/jpeg"  # the checked type


async def test_upload_storage_failure_is_clean(
    lan: httpx.AsyncClient, core: Core, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    blocker = tmp_path / "not-a-folder"
    blocker.write_bytes(b"")
    core.art.uploads_dir = blocker  # mkdir under a file fails
    with caplog.at_level(logging.WARNING):
        r = await lan.put(f"/api/games/{METROID}/art", content=png(), headers=cover())
    assert r.status_code == 507 and r.json()["code"] == "not_stored"
    assert str(tmp_path) not in r.text and str(tmp_path) not in caplog.text
    assert core.db.art(METROID) is None or core.db.art(METROID).source != "upload"  # type: ignore[union-attr]


async def test_games_list_and_pick_take_the_played_filter(lan: httpx.AsyncClient) -> None:
    everything = (await lan.get("/api/games", params={"limit": 500})).json()
    played = (await lan.get("/api/games", params={"played": "yes", "limit": 500})).json()
    never = (await lan.get("/api/games", params={"played": "no", "limit": 500})).json()
    assert {g["title"] for g in played["games"]} >= {"Super Metroid", "Sonic the Hedgehog"}
    assert played["total"] + never["total"] == everything["total"] > 0
    assert {g["id"] for g in played["games"]}.isdisjoint(g["id"] for g in never["games"])
    assert "Super Metroid" not in {g["title"] for g in never["games"]}  # the tile counts as played for either version
    both = (await lan.get("/api/games", params={"played": "no", "system": "SNES", "limit": 500})).json()
    assert {g["system_id"] for g in both["games"]} == {"SNES"} and both["total"] == len(both["games"]) > 0
    page = (await lan.get("/api/games", params={"played": "yes", "limit": 1, "offset": 1})).json()
    assert page["total"] == played["total"] and len(page["games"]) == 1
    for _ in range(20):
        picked = (await lan.get("/api/games/random", params={"played": "yes"})).json()
        assert picked["id"] in {g["id"] for g in played["games"]}
        picked = (await lan.get("/api/games/random", params={"played": "no"})).json()
        assert picked["id"] in {g["id"] for g in never["games"]}
    r = await lan.get("/api/games/random", params={"played": "yes", "favorites": "1"})  # nothing is starred yet
    assert r.status_code == 404 and r.json()["code"] == "no_match"


@pytest.mark.parametrize("value", ["maybe", "1", "true", "YES", "", "yes,no"])
async def test_a_bad_played_value_is_a_400(lan: httpx.AsyncClient, value: str) -> None:
    for path in ("/api/games", "/api/games/random"):
        r = await lan.get(path, params={"played": value})
        assert r.status_code == 400 and r.json()["code"] == "bad_request", (path, value)
        assert set(r.json()) == {"code", "message"}


# -- ratings (spec 9.5, 10) -----------------------------------------------------------------------


def rate(lan: httpx.AsyncClient, game: str, body: Any) -> Any:
    return lan.put(f"/api/games/{game}/rating", content=json.dumps(body), headers=W)


@pytest.mark.parametrize("stars", [0.5, 1, 1.5, 2, 2.5, 3, 3.5, 4, 4.5, 5, 3.0, 5.0])
async def test_every_accepted_rating(lan: httpx.AsyncClient, stars: float) -> None:
    r = await rate(lan, METROID_EUROPE, {"stars": stars})  # from the second version: the tile is rated
    assert r.status_code == 200
    game = r.json()
    assert game["id"] == METROID and game["rating"] == stars and "play" in game  # the whole single-game shape
    assert (await lan.get(f"/api/games/{METROID}")).json() == game
    listed = next(g for g in (await lan.get("/api/games", params={"q": "metroid"})).json()["games"])
    assert listed["rating"] == stars


@pytest.mark.parametrize(
    "body",
    [
        {"stars": 0},
        {"stars": 5.5},
        {"stars": 6},
        {"stars": -1},
        {"stars": 3.25},
        {"stars": 0.4},
        {"stars": "3.5"},
        {"stars": True},
        {"stars": None},
        {"stars": [3]},
        {"stars": 1e400},
        {},
        {"rating": 3.5},
        {"stars": 3.5, "extra": 1},
        [3.5],
        3.5,
    ],
    ids=repr,
)
async def test_refused_ratings_are_a_400_naming_the_range(lan: httpx.AsyncClient, body: Any) -> None:
    r = await lan.put(f"/api/games/{SONIC}/rating", content=json.dumps(body).replace("Infinity", "1e999"), headers=W)
    assert r.status_code == 400 and r.json()["code"] == "bad_request" and set(r.json()) == {"code", "message"}
    assert "0.5 to 5" in r.json()["message"] or "exactly" in r.json()["message"] or "object" in r.json()["message"]
    assert (await lan.get(f"/api/games/{SONIC}")).json()["rating"] is None  # nothing was stored


async def test_a_rating_that_is_not_json_is_refused(lan: httpx.AsyncClient) -> None:
    r = await lan.put(f"/api/games/{SONIC}/rating", content=b"stars=3", headers=W)
    assert r.status_code == 400 and r.json()["code"] == "bad_request"


async def test_unknown_game_and_clearing_nothing(lan: httpx.AsyncClient) -> None:
    for gid in ("x", "0" * 40, game_id("SNES", "Nothing (USA).sfc")):
        r = await rate(lan, gid, {"stars": 3})
        assert r.status_code == 404 and r.json()["code"] == "unknown_game", gid
        r = await lan.request("DELETE", f"/api/games/{gid}/rating", content=b"{}", headers=W)
        assert r.status_code == 404 and r.json()["code"] == "unknown_game", gid
    r = await lan.request("DELETE", f"/api/games/{SONIC}/rating", content=b"{}", headers=W)
    assert r.status_code == 404 and r.json()["code"] == "no_rating"
    assert "no rating" in r.json()["message"]


async def test_rate_change_and_clear_a_tile(lan: httpx.AsyncClient, core: Core) -> None:
    assert (await rate(lan, METROID, {"stars": 2})).json()["rating"] == 2
    again = (await rate(lan, METROID_EUROPE, {"stars": 4.5})).json()  # the other version replaces it
    assert again["rating"] == 4.5
    assert core.db._conn.execute("SELECT game_id FROM ratings").fetchall()[0][0] == METROID_EUROPE
    assert len(core.db._conn.execute("SELECT game_id FROM ratings").fetchall()) == 1
    cleared = await lan.request("DELETE", f"/api/games/{METROID}/rating", content=b"{}", headers=W)  # any version
    assert cleared.status_code == 200 and cleared.json()["rating"] is None and cleared.json()["id"] == METROID
    assert core.db._conn.execute("SELECT COUNT(*) FROM ratings").fetchone()[0] == 0


async def test_clearing_takes_no_body(lan: httpx.AsyncClient) -> None:
    await rate(lan, SONIC, {"stars": 3})
    r = await lan.request("DELETE", f"/api/games/{SONIC}/rating", content=b'{"stars": 3}', headers=W)
    assert r.status_code == 400
    assert (await lan.get(f"/api/games/{SONIC}")).json()["rating"] == 3


async def test_rating_changes_nothing_else(lan: httpx.AsyncClient, sim: Simulation) -> None:
    calls = [list(d.fake.methods) for d in sim.devices]
    before = (await lan.get("/api/games", params={"limit": 500})).json()["games"]
    await rate(lan, SONIC, {"stars": 5})
    after = (await lan.get("/api/games", params={"limit": 500})).json()["games"]
    assert [{**g, "rating": None} for g in after] == [{**g, "rating": None} for g in before]  # nothing but the rating
    assert [list(d.fake.methods) for d in sim.devices] == calls
    assert (await lan.get("/api/games/random")).status_code == 200  # Surprise me is unchanged


async def test_stats_ratings_block_is_the_same_for_every_period(lan: httpx.AsyncClient) -> None:
    await rate(lan, SONIC, {"stars": 5})
    await rate(lan, METROID_EUROPE, {"stars": 4})
    await rate(lan, FAMILY_ONLY, {"stars": 3.5})
    blocks = [(await lan.get("/api/stats", params={"period": p})).json()["ratings"] for p in ("7d", "30d", "all")]
    assert blocks[0] == blocks[1] == blocks[2]
    ratings = blocks[0]
    assert set(ratings) == {"rated", "average", "counts", "top", "systems", "revisit"}
    assert ratings["rated"] == 3 and ratings["average"] == round((5 + 4 + 3.5) / 3, 2)
    assert [c["stars"] for c in ratings["counts"]] == [0.5 * n for n in range(1, 11)]
    assert {c["stars"]: c["count"] for c in ratings["counts"] if c["count"]} == {5: 1, 4: 1, 3.5: 1}
    assert sum(c["count"] for c in ratings["counts"]) == ratings["rated"]
    assert [(g["title"], g["stars"]) for g in ratings["top"]] == [
        ("Sonic the Hedgehog", 5),
        ("Super Metroid", 4),
        ("Family Only Quest", 3.5),
    ]
    assert all(
        set(g) == {"game", "title", "system_id", "system_name", "stars", "seconds", "last_played"}
        for g in ratings["top"] + ratings["revisit"]
    )
    assert ratings["top"][1]["game"] == METROID  # the tile opens by its primary member
    assert all(set(s) == {"id", "name", "icon_url", "rated", "average"} for s in ratings["systems"])
    assert {s["id"]: (s["rated"], s["average"]) for s in ratings["systems"]} == {
        "Genesis": (1, 5),
        "SNES": (1, 4),
        "NES": (1, 3.5),
    }
    # Whether the simulated sessions (November 2026) are within 90 days depends on the clock: only these can be listed.
    assert {g["title"] for g in ratings["revisit"]} <= {"Sonic the Hedgehog", "Super Metroid"}


async def test_stats_ratings_with_nothing_rated(lan: httpx.AsyncClient) -> None:
    ratings = (await lan.get("/api/stats")).json()["ratings"]
    assert ratings["rated"] == 0 and ratings["average"] is None and ratings["top"] == []
    assert len(ratings["counts"]) == 10 and not any(c["count"] for c in ratings["counts"])
    assert ratings["systems"] == [] and ratings["revisit"] == []
