"""System icons (spec 10): the bundled drawings and their table, the custom-icon folder, and the route."""

import fnmatch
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
from cartridge.web.dto import system_dto
from cartridge.web.lan import build_lan_app
from cartridge.web.remote import build_remote_app
from tests.helpers import jwt_header, make_verifier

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
