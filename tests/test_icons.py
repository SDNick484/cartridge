"""System icons (spec 10): the bundled drawings and their table, the custom-icon folder, and the route."""

import asyncio
import fnmatch
import json
import logging
import tomllib
import xml.etree.ElementTree as ET
from collections.abc import AsyncIterator
from importlib import resources
from pathlib import Path

import httpx
import pytest

from cartridge.art import SYSTEM_COLORS
from cartridge.catalog import SystemItem
from cartridge.core import Core
from cartridge.icons import GENERIC, ICON_FILES, MAX_BYTES, IconStore, bundled_icon
from cartridge.ratelimit import TokenBucket
from cartridge.web.dto import system_dto
from cartridge.web.lan import LAN_WRITE_ROUTES, build_lan_app
from cartridge.web.remote import build_remote_app
from tests.helpers import W, jwt_header, make_verifier

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24
WEBP = b"RIFF\x1a\x00\x00\x00WEBPVP8 " + b"\x00" * 16
SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><rect width="4" height="4"/></svg>'
MAX_SVG_BYTES = 2048

STATIC = resources.files("cartridge").joinpath("static", "icons")


def bundled_files() -> list[str]:
    return sorted(p.name for p in STATIC.iterdir() if p.name.endswith(".svg"))


# -- the bundled set ------------------------------------------------------------------------------


def test_every_known_system_and_arcade_has_a_bundled_icon() -> None:
    for system_id in (*SYSTEM_COLORS, "Arcade"):
        assert system_id in ICON_FILES, system_id
        assert STATIC.joinpath(bundled_icon(system_id)).is_file(), system_id
        assert bundled_icon(system_id) != GENERIC, system_id


def test_every_table_entry_names_a_file_and_every_file_is_used() -> None:
    assert set(ICON_FILES.values()) | {GENERIC} == set(bundled_files())


def test_an_unknown_system_gets_the_generic_icon() -> None:
    assert bundled_icon("Atari7800") == GENERIC == "generic.svg"
    assert STATIC.joinpath(GENERIC).is_file()


@pytest.mark.parametrize("name", bundled_files())
def test_bundled_svg_is_plain_and_small(name: str) -> None:
    raw = STATIC.joinpath(name).read_bytes()
    assert len(raw) <= MAX_SVG_BYTES
    root = ET.fromstring(raw)  # parses
    assert root.tag == "{http://www.w3.org/2000/svg}svg"
    allowed = {"svg", "path", "rect", "circle", "g"}  # drawing shapes only: no script, image, use or foreignObject
    for node in root.iter():
        assert node.tag.rsplit("}", 1)[-1] in allowed, node.tag
        for attr, value in node.attrib.items():
            assert not attr.rsplit("}", 1)[-1].startswith("on"), attr  # no event handlers
            assert "href" not in attr and "url(" not in value and "//" not in value.replace("http://www.w3.org", "")
    text = raw.decode().lower()
    assert "<script" not in text and "data:" not in text and "<image" not in text and "<style" not in text
    assert "http" not in text.replace("http://www.w3.org/2000/svg", "")  # only the namespace


def test_the_icons_are_in_the_package_data() -> None:
    """What the built wheel carries: every bundled icon matches a package-data pattern of pyproject.toml."""
    root = Path(__file__).resolve().parent.parent
    data = tomllib.loads((root / "pyproject.toml").read_text())["tool"]["setuptools"]["package-data"]["cartridge"]
    assert "static/icons/*" in data
    for name in bundled_files():
        assert any(fnmatch.fnmatch(f"static/icons/{name}", pattern) for pattern in data), name
    # The installed copy (the Alpine smoke test runs this too) serves them from the package.
    for name in set(ICON_FILES.values()) | {GENERIC}:
        assert resources.files("cartridge").joinpath("static", "icons", name).is_file(), name


# -- the custom-icon folder -----------------------------------------------------------------------


def test_a_missing_folder_is_fine_and_is_not_created(tmp_path: Path) -> None:
    store = IconStore(tmp_path / "icons")
    assert store.find("SNES") is None and store.url("SNES") == "/static/icons/snes.svg"
    assert not (tmp_path / "icons").exists()


def test_png_and_webp_override_the_bundled_icon(tmp_path: Path) -> None:
    (tmp_path / "SNES.png").write_bytes(PNG)
    (tmp_path / "Odd-One.webp").write_bytes(WEBP)
    store = IconStore(tmp_path)
    assert store.url("SNES").startswith("/icons/SNES?v=")
    body, icon = store.read("SNES") or (b"", None)
    assert body == PNG and icon is not None and icon.content_type == "image/png"
    assert store.url("Odd-One").startswith("/icons/Odd-One?v=")  # an unknown system can have one too
    assert store.url("NES") == "/static/icons/nes.svg"  # matched by exact id
    assert store.url("snes").startswith("/static/icons/")


def test_the_version_changes_when_the_picture_does(tmp_path: Path) -> None:
    store = IconStore(tmp_path)
    (tmp_path / "SNES.png").write_bytes(PNG)
    first = store.url("SNES")
    (tmp_path / "SNES.png").write_bytes(PNG + b"\x01")
    assert store.url("SNES") != first


@pytest.mark.parametrize(
    ("name", "content", "why"),
    [
        ("SNES.png", PNG + b"\x00" * MAX_BYTES, "larger than 256 KB"),
        ("SNES.png", WEBP, "not a PNG"),  # mistyped: a WebP named .png
        ("SNES.webp", PNG, "not a WEBP"),
        ("SNES.png", SVG, "not a PNG"),  # an SVG renamed
        ("SNES.svg", SVG, "SVG is not accepted"),
        ("SNES.png", b"", "not a PNG"),
    ],
)
def test_a_bad_override_is_ignored_with_one_log_line(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, name: str, content: bytes, why: str
) -> None:
    (tmp_path / name).write_bytes(content)
    store = IconStore(tmp_path)
    with caplog.at_level(logging.INFO, logger="cartridge.icons"):
        for _ in range(3):  # asked again and again, it is logged once
            assert store.url("SNES") == "/static/icons/snes.svg"
            assert store.read("SNES") is None
    lines = [r.getMessage() for r in caplog.records if r.name == "cartridge.icons"]
    assert len(lines) == 1 and "SNES" in lines[0] and why in lines[0]
    assert str(tmp_path) not in lines[0] and name not in lines[0]


def test_ids_that_could_reach_other_files_are_refused(tmp_path: Path) -> None:
    (tmp_path / "icons").mkdir()
    (tmp_path / "secret.png").write_bytes(PNG)
    store = IconStore(tmp_path / "icons")
    for bad in ("../secret", "..", "a/b", "", ".hidden", "x" * 65):
        assert store.find(bad) is None


# -- the web layer, on both apps ------------------------------------------------------------------


@pytest.fixture
async def apps(core: Core) -> AsyncIterator[dict[str, httpx.AsyncClient]]:
    lan = httpx.AsyncClient(
        transport=httpx.ASGITransport(build_lan_app(core, frozenset({"cartridge.local"}))),
        base_url="http://cartridge.local",
    )
    remote = httpx.AsyncClient(
        transport=httpx.ASGITransport(build_remote_app(core, make_verifier())),
        base_url="http://games.example.com",
        headers=jwt_header(),
    )
    async with lan, remote:
        yield {"lan": lan, "remote": remote}


def icons_dir(core: Core) -> Path:
    folder = core.settings.data_dir / "icons"
    folder.mkdir(exist_ok=True)
    return folder


@pytest.mark.anyio
@pytest.mark.parametrize("app", ["lan", "remote"])
async def test_systems_carry_an_icon_url(apps: dict[str, httpx.AsyncClient], app: str) -> None:
    systems = (await apps[app].get("/api/systems")).json()
    assert {s["id"]: s["icon_url"] for s in systems} == {
        "Genesis": "/static/icons/genesis.svg",
        "NES": "/static/icons/nes.svg",
        "SNES": "/static/icons/snes.svg",
    }
    for s in systems:  # what the URL names is served, with the fixed headers
        r = await apps[app].get(s["icon_url"])
        assert r.status_code == 200 and r.headers["content-type"].startswith("image/svg+xml")
        assert r.headers["x-content-type-options"] == "nosniff"


@pytest.mark.anyio
async def test_an_unknown_system_gets_the_generic_icon_in_the_dto(
    core: Core, apps: dict[str, httpx.AsyncClient]
) -> None:
    dto = system_dto(SystemItem("Atari7800", "Atari 7800", None, 3), core.icons)
    assert dto["icon_url"] == "/static/icons/generic.svg"
    assert (await apps["lan"].get(dto["icon_url"])).status_code == 200


@pytest.mark.anyio
@pytest.mark.parametrize("app", ["lan", "remote"])
async def test_an_override_is_served_and_replaces_the_bundled_url(
    core: Core, apps: dict[str, httpx.AsyncClient], app: str
) -> None:
    (icons_dir(core) / "SNES.png").write_bytes(PNG)
    systems = {s["id"]: s["icon_url"] for s in (await apps[app].get("/api/systems")).json()}
    url = systems["SNES"]
    assert url.startswith("/icons/SNES?v=") and systems["NES"] == "/static/icons/nes.svg"
    r = await apps[app].get(url)
    assert r.status_code == 200 and r.content == PNG
    assert r.headers["content-type"] == "image/png" and r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["etag"] and "no-cache" in r.headers["cache-control"]
    again = await apps[app].get(url, headers={"If-None-Match": r.headers["etag"]})
    assert again.status_code == 304 and again.headers["etag"] == r.headers["etag"]
    (icons_dir(core) / "SNES.png").write_bytes(PNG + b"\x01")  # replaced: a new URL, a new tag
    changed = {s["id"]: s["icon_url"] for s in (await apps[app].get("/api/systems")).json()}["SNES"]
    assert changed != url


@pytest.mark.anyio
@pytest.mark.parametrize("app", ["lan", "remote"])
async def test_the_route_serves_only_overrides_by_system_id(
    core: Core, apps: dict[str, httpx.AsyncClient], app: str
) -> None:
    folder = icons_dir(core)
    (folder / "SNES.png").write_bytes(PNG)
    (folder / "other.png").write_bytes(PNG)
    for path in ("/icons/NES", "/icons/SNES.png", "/icons/other.png", "/icons/..%2Fother", "/icons/x"):
        r = await apps[app].get(path)
        assert r.status_code == 404 and set(r.json()) == {"code", "message"}, path
    assert (await apps[app].get("/icons/SNES")).status_code == 200


@pytest.mark.anyio
async def test_a_bad_override_is_ignored_by_the_api(
    core: Core, apps: dict[str, httpx.AsyncClient], caplog: pytest.LogCaptureFixture
) -> None:
    folder = icons_dir(core)
    (folder / "SNES.png").write_bytes(PNG + b"\x00" * MAX_BYTES)
    (folder / "NES.png").write_bytes(SVG)
    (folder / "Genesis.svg").write_bytes(SVG)
    with caplog.at_level(logging.INFO, logger="cartridge.icons"):
        for app in ("lan", "remote"):
            systems = {s["id"]: s["icon_url"] for s in (await apps[app].get("/api/systems")).json()}
            assert all(u.startswith("/static/icons/") for u in systems.values())
            assert (await apps[app].get("/icons/SNES")).status_code == 404
    lines = [r.getMessage() for r in caplog.records if r.name == "cartridge.icons"]
    assert len(lines) == 3 and all(str(folder) not in line for line in lines)
    assert sorted(next(sid for sid in ("SNES", "NES", "Genesis") if sid in line) for line in lines) == [
        "Genesis",
        "NES",
        "SNES",
    ]


# -- icons chosen in the browser: the store (spec 10) ---------------------------------------------


def test_the_four_sources_come_in_order(tmp_path: Path) -> None:
    dropped, uploads = tmp_path / "icons", tmp_path / "uploads" / "icons"
    dropped.mkdir()
    store = IconStore(dropped, uploads)
    assert store.url("SNES") == "/static/icons/snes.svg"  # bundled
    assert store.url("Odd-One") == "/static/icons/generic.svg"  # generic, for an id that has no drawing
    (dropped / "SNES.png").write_bytes(PNG)
    (dropped / "Odd-One.webp").write_bytes(WEBP)
    assert store.url("SNES").startswith("/icons/SNES?v=") and not store.is_upload("SNES")  # dropped in
    store.store("SNES", PNG + b"\x01", "image/png")
    found = store.find("SNES")
    assert found is not None and found.uploaded and found.path.parent == uploads  # uploaded wins over dropped in
    assert store.is_upload("SNES") and store.is_upload("Odd-One") is False
    body, _ = store.read("SNES") or (b"", None)
    assert body == PNG + b"\x01"
    assert store.remove("SNES") is True  # only the upload goes: the dropped-in file shows again
    found = store.find("SNES")
    assert found is not None and not found.uploaded and found.path == dropped / "SNES.png"
    (dropped / "SNES.png").unlink()
    assert store.url("SNES") == "/static/icons/snes.svg"  # and then the bundled drawing
    assert store.remove("SNES") is False  # nothing left to remove


def test_an_upload_survives_a_restart_and_changes_the_version(tmp_path: Path) -> None:
    uploads = tmp_path / "uploads" / "icons"
    first = IconStore(tmp_path / "icons", uploads)
    first.store("SNES", PNG, "image/png")
    before = first.url("SNES")
    again = IconStore(tmp_path / "icons", uploads)  # a new process
    assert again.url("SNES") == before and again.is_upload("SNES")
    again.store("SNES", PNG + b"\x02", "image/png")
    assert again.url("SNES") != before  # a new picture is a new URL, so no browser shows the old one
    assert not (tmp_path / "icons").exists()  # the dropped-in folder is never created


def test_a_store_writes_by_temporary_file_and_keeps_one_extension(tmp_path: Path) -> None:
    store = IconStore(tmp_path / "icons", tmp_path / "up")
    store.store("SNES", PNG, "image/png")
    store.store("SNES", WEBP, "image/webp")  # the same system in the other type replaces it
    assert sorted(p.name for p in (tmp_path / "up").iterdir()) == ["SNES.webp"]
    found = store.find("SNES")
    assert found is not None and found.content_type == "image/webp"


@pytest.mark.parametrize("bad", ["../secret", "..", "a/b", "", ".hidden", "x" * 65, "a b"])
def test_an_id_that_could_name_another_file_is_never_stored(tmp_path: Path, bad: str) -> None:
    store = IconStore(tmp_path / "icons", tmp_path / "up")
    with pytest.raises(ValueError):
        store.store(bad, PNG, "image/png")
    assert store.remove(bad) is False
    assert not (tmp_path / "up").exists() and list(tmp_path.rglob("secret*")) == []


def test_a_corrupt_upload_is_ignored_and_a_dropped_in_file_shows(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    dropped, uploads = tmp_path / "icons", tmp_path / "up"
    dropped.mkdir()
    uploads.mkdir()
    (dropped / "SNES.png").write_bytes(PNG)
    (uploads / "SNES.png").write_bytes(b"not an image")
    store = IconStore(dropped, uploads)
    with caplog.at_level(logging.INFO, logger="cartridge.icons"):
        found = store.find("SNES")
    assert found is not None and not found.uploaded
    lines = [r.getMessage() for r in caplog.records if r.name == "cartridge.icons"]
    assert len(lines) == 1 and "uploaded icon for system SNES" in lines[0] and str(tmp_path) not in lines[0]


# -- icons chosen in the browser: the routes ------------------------------------------------------

IMG = {"X-Cartridge": "1"}
ICON_URL = "/api/systems/SNES/icon"


def image(content_type: str = "image/png") -> dict[str, str]:
    return {**IMG, "Content-Type": content_type}


class Chunks:
    """A streamed body with no Content-Length that counts how much of it the server pulled."""

    def __init__(self, total: int, head: bytes = b"") -> None:
        self.total, self.head, self.sent = total, head, 0

    async def __aiter__(self):  # type: ignore[no-untyped-def]
        if self.head:
            self.sent += len(self.head)
            yield self.head
        while self.sent < self.total:
            self.sent += 65536
            yield b"\0" * 65536


def uploaded_files(core: Core) -> list[str]:
    folder = core.settings.data_dir / "uploads" / "icons"
    return sorted(p.name for p in folder.iterdir()) if folder.exists() else []


@pytest.mark.anyio
async def test_put_and_delete_a_system_icon(core: Core, apps: dict[str, httpx.AsyncClient]) -> None:
    lan = apps["lan"]
    r = await lan.put("/api/systems/snes/icon", content=PNG, headers=image())  # any case finds the system
    assert r.status_code == 200
    dto = r.json()
    assert set(dto) == {"id", "name", "manufacturer", "game_count", "pinned", "icon_url", "icon_uploaded"}
    assert dto["id"] == "SNES" and dto["icon_uploaded"] is True and dto["icon_url"].startswith("/icons/SNES?v=")
    assert uploaded_files(core) == ["SNES.png"]
    assert not (core.settings.data_dir / "icons").exists()  # the dropped-in folder is never created
    for app in ("lan", "remote"):  # both apps show the result
        listed = {s["id"]: s for s in (await apps[app].get("/api/systems")).json()}
        assert listed["SNES"]["icon_url"] == dto["icon_url"] and listed["SNES"]["icon_uploaded"] is True
        assert listed["NES"]["icon_uploaded"] is False
        served = await apps[app].get(dto["icon_url"])
        assert served.status_code == 200 and served.content == PNG and served.headers["content-type"] == "image/png"
    again = await lan.put(ICON_URL, content=PNG + b"\x01", headers=image())  # a new picture, a new version
    assert again.json()["icon_url"] != dto["icon_url"]

    webp = await lan.put(ICON_URL, content=WEBP, headers=image("image/webp"))
    assert webp.status_code == 200 and uploaded_files(core) == ["SNES.webp"]

    gone = await lan.request("DELETE", ICON_URL, content=b"{}", headers=W)
    assert gone.status_code == 200
    assert gone.json()["icon_uploaded"] is False and gone.json()["icon_url"] == "/static/icons/snes.svg"
    assert uploaded_files(core) == []
    assert (await apps["remote"].get("/icons/SNES")).status_code == 404
    none = await lan.request("DELETE", ICON_URL, content=b"{}", headers=W)
    assert none.status_code == 404 and none.json()["code"] == "no_upload"
    assert "no icon of your own" in none.json()["message"]


@pytest.mark.anyio
async def test_delete_goes_back_to_a_dropped_in_file(core: Core, apps: dict[str, httpx.AsyncClient]) -> None:
    (icons_dir(core) / "SNES.png").write_bytes(PNG + b"dropped")
    before = {s["id"]: s for s in (await apps["lan"].get("/api/systems")).json()}["SNES"]
    assert before["icon_uploaded"] is False
    up = await apps["lan"].put(ICON_URL, content=PNG + b"uploaded", headers=image())
    assert up.json()["icon_uploaded"] is True
    assert (await apps["lan"].get(up.json()["icon_url"])).content == PNG + b"uploaded"
    down = await apps["lan"].request("DELETE", ICON_URL, content=b"{}", headers=W)
    assert down.json()["icon_uploaded"] is False and down.json()["icon_url"] == before["icon_url"]
    assert (icons_dir(core) / "SNES.png").read_bytes() == PNG + b"dropped"  # never touched
    assert (await apps["lan"].get(down.json()["icon_url"])).content == PNG + b"dropped"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("system", "content_type", "body", "status", "code"),
    [
        ("Saturn", "image/png", PNG, 404, "unknown_system"),
        ("..%2f..%2fetc", "image/png", PNG, 403, "bad_request"),  # never reaches the route: the guard refuses it
        ("SNES", "image/svg+xml", SVG, 415, "unsupported_type"),
        ("SNES", "image/jpeg", b"\xff\xd8\xff\xe0 a JPEG", 415, "unsupported_type"),
        ("SNES", "image/gif", b"GIF89a", 415, "unsupported_type"),
        ("SNES", "image/png", WEBP, 415, "unsupported_type"),  # signature against the declared type
        ("SNES", "image/webp", PNG, 415, "unsupported_type"),
        ("SNES", "image/png", SVG, 415, "unsupported_type"),
        ("SNES", "image/png", b"", 415, "unsupported_type"),
    ],
)
async def test_icon_upload_refusals(
    core: Core, apps: dict[str, httpx.AsyncClient], system: str, content_type: str, body: bytes, status: int, code: str
) -> None:
    r = await apps["lan"].put(f"/api/systems/{system}/icon", content=body, headers=image(content_type))
    assert r.status_code == status and r.json()["code"] == code and set(r.json()) == {"code", "message"}
    if status == 415:
        assert "PNG or WebP" in r.json()["message"]
    assert uploaded_files(core) == []


@pytest.mark.anyio
async def test_the_messages_for_svg_and_jpeg_name_the_two_accepted_types(apps: dict[str, httpx.AsyncClient]) -> None:
    for content_type, body in (("image/svg+xml", SVG), ("image/jpeg", b"\xff\xd8\xff")):
        r = await apps["lan"].put(ICON_URL, content=body, headers=image(content_type))
        assert r.status_code == 415 and "PNG or WebP" in r.json()["message"]


@pytest.mark.anyio
async def test_icon_too_large_by_header_and_by_stream(core: Core, apps: dict[str, httpx.AsyncClient]) -> None:
    lan = apps["lan"]
    body = Chunks(MAX_BYTES + 1, PNG)
    r = await lan.put(ICON_URL, content=body, headers={**image(), "Content-Length": str(MAX_BYTES + 1)})
    assert r.status_code == 413 and r.json()["code"] == "too_large" and "256 KB" in r.json()["message"]
    assert body.sent == 0  # refused before a byte was read
    streamed = Chunks(8 * MAX_BYTES, PNG)
    r = await lan.put(ICON_URL, content=streamed, headers=image())
    assert r.status_code == 413 and r.json()["code"] == "too_large"
    assert streamed.sent <= MAX_BYTES + 2 * 65536  # dropped as soon as it passed the limit
    assert uploaded_files(core) == []
    exactly = PNG + b"\0" * (MAX_BYTES - len(PNG))  # the limit itself is allowed, as for a dropped-in file
    assert (await lan.put(ICON_URL, content=exactly, headers=image())).status_code == 200


@pytest.mark.anyio
async def test_icon_checks_run_in_order(core: Core, apps: dict[str, httpx.AsyncClient]) -> None:
    huge = {"Content-Length": str(MAX_BYTES + 1)}
    cases = [
        ("Saturn", {**image("image/gif"), **huge}, 404),  # the system before the type
        ("SNES", {**image("image/gif"), **huge}, 415),  # the type before the declared length
        ("SNES", {**image(), **huge}, 413),  # the declared length before the signature
    ]
    for system, headers, status in cases:
        body = Chunks(MAX_BYTES + 1, b"not an image")
        r = await apps["lan"].put(f"/api/systems/{system}/icon", content=body, headers=headers)
        assert r.status_code == status, headers
        assert body.sent == 0
    # the signature is the last check: the whole body was read to find it out
    r = await apps["lan"].put(ICON_URL, content=b"not an image", headers=image())
    assert r.status_code == 415 and uploaded_files(core) == []


@pytest.mark.anyio
async def test_icon_writes_use_the_settings_bucket_before_the_body(
    core: Core, apps: dict[str, httpx.AsyncClient]
) -> None:
    lan = apps["lan"]
    now = [0.0]
    core.settings_writes = TokenBucket(3, 1 / 5, clock=lambda: now[0])
    for _ in range(2):  # refused before the bucket: they cost no token
        assert (await lan.put(ICON_URL, content=b"x", headers=image("image/gif"))).status_code == 415
    assert (await lan.put(ICON_URL, content=PNG, headers=image())).status_code == 200
    assert (await lan.put("/api/ribbon", content=json.dumps({"systems": ["SNES"]}), headers=W)).status_code == 200
    assert (await lan.request("DELETE", ICON_URL, content=b"{}", headers=W)).status_code == 200  # the third token
    body = Chunks(MAX_BYTES, PNG)
    limited = await lan.put(ICON_URL, content=body, headers=image())
    assert limited.status_code == 429 and limited.json()["code"] == "rate_limited"
    assert limited.headers["retry-after"] == "5" and "wait 5 s" in limited.json()["message"]
    assert body.sent == 0 and uploaded_files(core) == []
    assert (await lan.request("DELETE", ICON_URL, content=b"{}", headers=W)).status_code == 429  # the same bucket
    now[0] += 5.0
    assert (await lan.put(ICON_URL, content=PNG, headers=image())).status_code == 200


@pytest.mark.anyio
async def test_icon_writes_do_not_use_the_cover_bucket(core: Core, apps: dict[str, httpx.AsyncClient]) -> None:
    core.art.uploads = TokenBucket(1, 1 / 5, clock=lambda: 0.0)
    core.art.uploads.take()
    assert (await apps["lan"].put(ICON_URL, content=PNG, headers=image())).status_code == 200


@pytest.mark.anyio
async def test_an_icon_write_tells_open_browsers_with_the_ribbon_event(
    core: Core, apps: dict[str, httpx.AsyncClient]
) -> None:
    async with core.hub.subscribe("lan") as events:
        r = await apps["lan"].put(ICON_URL, content=PNG, headers=image())
        assert r.status_code == 200
        assert await asyncio.wait_for(anext(events), 2) == {"type": "ribbon"}
        await apps["lan"].request("DELETE", ICON_URL, content=b"{}", headers=W)
        assert await asyncio.wait_for(anext(events), 2) == {"type": "ribbon"}
        refused = await apps["lan"].put(ICON_URL, content=SVG, headers=image("image/svg+xml"))
        assert refused.status_code == 415
        with pytest.raises(TimeoutError):  # a refusal announces nothing
            await asyncio.wait_for(anext(events), 0.2)


@pytest.mark.anyio
async def test_icon_guards(apps: dict[str, httpx.AsyncClient]) -> None:
    lan = apps["lan"]
    for headers in (
        {"Content-Type": "image/png"},  # no X-Cartridge
        {**image(), "Origin": "http://evil.example.com"},
        {**IMG, "Content-Type": "application/json"},  # this route takes an image
        {**IMG, "Content-Type": "text/plain"},
        {**IMG, "Content-Type": "multipart/form-data; boundary=x"},
        IMG,
        {**image(), "X-Forwarded-For": "198.51.100.7"},
    ):
        r = await lan.put(ICON_URL, content=PNG, headers=headers)
        assert r.status_code == 403 and r.json()["code"] == "bad_request", headers
    assert (await lan.put(ICON_URL + "/", content=PNG, headers=image())).status_code == 403  # no near-miss exemption
    assert (await lan.post(ICON_URL, content=PNG, headers=image())).status_code == 403
    assert (await lan.request("DELETE", ICON_URL, content=PNG, headers=image())).status_code == 403  # JSON only
    assert (await lan.get(ICON_URL)).status_code == 405


@pytest.mark.anyio
@pytest.mark.parametrize("method", ["PUT", "DELETE"])
async def test_the_remote_app_has_no_icon_route(apps: dict[str, httpx.AsyncClient], method: str) -> None:
    headers = {**image(), "Origin": "http://games.example.com"}
    r = await apps["remote"].request(method, ICON_URL, content=PNG, headers=headers)
    assert r.status_code in (404, 405)
    assert (await apps["remote"].get("/api/systems")).json()[0]["icon_uploaded"] is False


def test_the_icon_routes_are_in_the_write_table() -> None:
    assert ("PUT", "/api/systems/{id}/icon") in LAN_WRITE_ROUTES
    assert ("DELETE", "/api/systems/{id}/icon") in LAN_WRITE_ROUTES


@pytest.mark.anyio
async def test_icon_body_and_file_name_are_never_logged_or_used(
    core: Core, apps: dict[str, httpx.AsyncClient], caplog: pytest.LogCaptureFixture
) -> None:
    marker = b"BODY-MARKER-5d1e"
    headers = {
        **image(),
        "Content-Disposition": 'attachment; filename="../../evil.png"',
        "X-File-Name": "../../evil.png",
    }
    with caplog.at_level(logging.DEBUG):
        ok = await apps["lan"].put(f"{ICON_URL}?name=../../evil.png", content=PNG + marker, headers=headers)
        bad = await apps["lan"].put(ICON_URL, content=b"\xff\xd8\xff" + marker, headers=image())
        big = await apps["lan"].put(ICON_URL, content=Chunks(2 * MAX_BYTES, marker), headers=image())
    assert (ok.status_code, bad.status_code, big.status_code) == (200, 415, 413)
    assert "BODY-MARKER" not in caplog.text
    assert uploaded_files(core) == ["SNES.png"]  # named by system id alone
    assert not list(core.settings.data_dir.parent.rglob("*evil*"))


@pytest.mark.anyio
async def test_icon_storage_failure_is_clean(
    core: Core, apps: dict[str, httpx.AsyncClient], tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    blocker = tmp_path / "not-a-folder"
    blocker.write_bytes(b"")
    core.icons = IconStore(core.settings.data_dir / "icons", blocker / "icons")  # mkdir under a file fails
    with caplog.at_level(logging.WARNING):
        r = await apps["lan"].put(ICON_URL, content=PNG, headers=image())
    assert r.status_code == 507 and r.json()["code"] == "not_stored"
    assert str(tmp_path) not in r.text and str(tmp_path) not in caplog.text
