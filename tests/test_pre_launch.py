"""The pre-launch hook (spec 7.3, 9.9) against a local HTTP receiver: order, payload, failure modes, secrecy."""

import asyncio
import contextlib
import logging
import socket
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web

from cartridge import __version__
from cartridge.catalog import Catalog
from cartridge.config import load_devices
from cartridge.db import Database
from cartridge.errors import ApiError
from cartridge.events import EventHub
from cartridge.hook import remember_secret
from cartridge.launch import LaunchService
from cartridge.logsafe import RedactingFormatter
from cartridge.registry import DeviceRegistry
from cartridge.sim.harness import Simulation
from tests.conftest import family, office
from tests.test_launch import METROID, REJECTIONS, SONIC, Clock, Env, Setup, launches, play, req, wait_for

pytestmark = pytest.mark.anyio

SECRET = "s3cr3t-webhook-id"
DEVICE_CALLS = ("media.meta", "stop", "run")
CONTINUE_NOTE = "Started Sonic the Hedgehog on Family Room, but the pre-launch hook did not answer."


@dataclass
class Hit:
    path: str
    headers: dict[str, str]
    body: Any
    methods_before: list[str]  # what the family-room fake had been asked when the hook arrived


@dataclass
class Receiver:
    """A local webhook receiver whose answer each test chooses."""

    status: int = 204
    delay: float = 0.0
    snapshot: Callable[[], list[str]] = list
    hits: list[Hit] = field(default_factory=list)
    port: int = 0
    _runner: web.AppRunner | None = None

    def url(self, path: str = f"/api/webhook/{SECRET}") -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    async def start(self) -> None:
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self._handle)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        assert site._server is not None
        self.port = int(site._server.sockets[0].getsockname()[1])  # type: ignore[attr-defined]

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        self.hits.append(Hit(request.path, dict(request.headers), await request.json(), self.snapshot()))
        if self.delay:
            await asyncio.sleep(self.delay)
        headers = {"Location": self.url("/elsewhere")} if 300 <= self.status < 400 else None
        return web.Response(status=self.status, headers=headers, text="body that is never read")


def closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture
async def receiver() -> AsyncIterator[Receiver]:
    r = Receiver()
    await r.start()
    yield r
    await r.stop()


class Sleeps:
    """Stands in for asyncio.sleep in the launch service: records each wait and what the device had seen by then."""

    def __init__(self) -> None:
        self.calls: list[tuple[float, list[str]]] = []
        self.snapshot: Callable[[], list[str]] = list

    async def __call__(self, seconds: float) -> None:
        self.calls.append((seconds, self.snapshot()))


Build = Callable[..., Awaitable[Env]]


@pytest.fixture
async def build(sim: Simulation, db: Database, tmp_path: Path, receiver: Receiver) -> AsyncIterator[Build]:
    """build(family_room={...}, office={...}) -> Env; the receiver snapshots family-room's calls on each hit."""
    made: list[DeviceRegistry] = []
    sleeps = Sleeps()

    async def make(**hooks: dict[str, Any]) -> Env:
        sim.pre_launch.update({name.replace("_", "-"): block for name, block in hooks.items()})
        clock = Clock()
        registry = DeviceRegistry(load_devices(sim.write_devices(tmp_path / "devices.yaml")), clock=clock)
        made.append(registry)
        await registry.start()
        await wait_for(lambda: all(registry.status(n).online for n in registry.names()))
        hub = EventHub()
        catalog = Catalog(db, registry, hub)
        await catalog.sync("family-room")
        await catalog.sync("office")
        receiver.snapshot = lambda: list(family(sim).fake.methods)
        sleeps.snapshot = receiver.snapshot
        svc = LaunchService(catalog, registry, db, hub, clock=clock, sleep=sleeps)
        env = Env(sim, db, registry, hub, catalog, svc, clock)
        env.sleeps = sleeps  # type: ignore[attr-defined]
        return env

    yield make
    for registry in made:
        await registry.close()


def device_calls(methods: list[str]) -> list[str]:
    return [m for m in methods if m in DEVICE_CALLS]


async def test_hook_arrives_before_any_device_call(build: Build, receiver: Receiver) -> None:
    env = await build(family_room={"url": receiver.url()})
    start = len(env.fake.methods)
    result = await env.svc.launch(req())
    assert result == {"device": "family-room", "game": SONIC, "started": True}
    (hit,) = receiver.hits
    assert hit.path == f"/api/webhook/{SECRET}"
    assert device_calls(hit.methods_before[start:]) == []
    assert "run" in env.fake.methods[start:]
    assert hit.body == {
        "event": "pre_launch",
        "device": "family-room",
        "label": "Family Room",
        "game": {"title": "Sonic the Hedgehog", "system_id": "Genesis", "system_name": "Genesis"},
    }
    assert hit.headers["User-Agent"] == f"cartridge/{__version__}"
    assert hit.headers["Content-Type"] == "application/json"
    assert launches(env.db) == [("family-room", "ok", None)]


async def test_replacing_launch_sends_one_hook_before_the_stop(build: Build, receiver: Receiver) -> None:
    env = await build(family_room={"url": receiver.url()})
    await play(env)
    start = len(env.fake.methods)
    await env.svc.launch(req(replace=True))
    (hit,) = receiver.hits
    assert device_calls(hit.methods_before[start:]) == []
    after = device_calls(env.fake.methods[start:])
    assert after.index("stop") < after.index("run")


async def test_hook_fires_only_on_its_own_device(build: Build, receiver: Receiver) -> None:
    env = await build(family_room={"url": receiver.url()})
    await env.svc.launch(req(METROID, "office", rid="o"))
    assert receiver.hits == []
    assert office(env.sim).fake.methods.count("run") == 1


@pytest.mark.parametrize("case", REJECTIONS, ids=[c[0] for c in REJECTIONS])
async def test_rejections_send_no_hook(
    build: Build, receiver: Receiver, case: tuple[str, Any, Setup, int, str]
) -> None:
    _, request, setup, _status, code = case
    env = await build(family_room={"url": receiver.url()}, office={"url": receiver.url("/office")})
    await setup(env)  # the rate-limit setup launches four times, which do send hooks
    before, calls = len(receiver.hits), env.calls()
    with pytest.raises(ApiError) as caught:
        await env.svc.launch(request)
    assert caught.value.code == code
    assert len(receiver.hits) == before
    assert env.calls() == calls


async def test_double_tap_sends_one_hook(build: Build, receiver: Receiver) -> None:
    env = await build(family_room={"url": receiver.url()})
    first = await env.svc.launch(req(rid="tap"))
    assert await env.svc.launch(req(rid="tap")) == first
    assert len(receiver.hits) == 1


async def test_menu_and_sync_send_no_hook(build: Build, receiver: Receiver) -> None:
    env = await build(family_room={"url": receiver.url()})
    await play(env)
    await env.svc.return_to_menu("family-room")
    await env.catalog.sync("family-room")
    assert receiver.hits == []


async def test_wait_seconds_is_honored_after_the_hook_and_before_the_launch(build: Build, receiver: Receiver) -> None:
    env = await build(family_room={"url": receiver.url(), "wait_seconds": 7})
    start = len(env.fake.methods)
    await env.svc.launch(req())
    ((seconds, seen),) = env.sleeps.calls  # type: ignore[attr-defined]
    assert seconds == 7
    assert len(receiver.hits) == 1
    assert "run" not in seen[start:] and "run" in env.fake.methods[start:]


async def test_no_wait_when_the_hook_failed(build: Build, receiver: Receiver) -> None:
    receiver.status = 500
    env = await build(family_room={"url": receiver.url(), "wait_seconds": 7})
    assert (await env.svc.launch(req()))["note"] == CONTINUE_NOTE
    assert env.sleeps.calls == []  # type: ignore[attr-defined]


FAILURES = ["timeout", "refused", "status-500", "redirect"]


async def arrange(failure: str, receiver: Receiver, monkeypatch: pytest.MonkeyPatch) -> str:
    """Set the receiver up to fail this way; returns the hook URL to configure."""
    if failure == "timeout":
        monkeypatch.setattr("cartridge.hook.HOOK_TIMEOUT", 0.2)
        receiver.delay = 2.0
    elif failure == "refused":
        return f"http://127.0.0.1:{closed_port()}/api/webhook/{SECRET}"
    elif failure == "status-500":
        receiver.status = 500
    else:
        receiver.status = 302
    return receiver.url()


@pytest.mark.parametrize("failure", FAILURES)
async def test_failure_with_continue_launches_with_a_note(
    build: Build, receiver: Receiver, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    url = await arrange(failure, receiver, monkeypatch)
    env = await build(family_room={"url": url})  # on_failure defaults to continue
    start = len(env.fake.methods)
    result = await env.svc.launch(req())
    assert result == {"device": "family-room", "game": SONIC, "started": True, "note": CONTINUE_NOTE}
    assert "run" in env.fake.methods[start:]
    assert launches(env.db) == [("family-room", "ok", None)]
    assert [h.path for h in receiver.hits] == ([] if failure == "refused" else [f"/api/webhook/{SECRET}"])


@pytest.mark.parametrize("failure", FAILURES)
async def test_failure_with_abort_refuses_and_reaches_no_device(
    build: Build, receiver: Receiver, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    url = await arrange(failure, receiver, monkeypatch)
    env = await build(family_room={"url": url, "on_failure": "abort"})
    start = len(env.fake.methods)
    with pytest.raises(ApiError) as caught:
        await env.svc.launch(req())
    err = caught.value
    assert (err.status, err.code) == (502, "hook_failed")
    assert err.message == (
        "Family Room's pre-launch hook did not answer, so Sonic the Hedgehog wasn't started; "
        "check what receives the hook, or set on_failure: continue."
    )
    assert SECRET not in repr(err.extra) and "127.0.0.1" not in err.message
    assert device_calls(env.fake.methods[start:]) == []
    assert launches(env.db) == [("family-room", "hook_failed", None)]
    assert [h.path for h in receiver.hits] == ([] if failure == "refused" else [f"/api/webhook/{SECRET}"])


@pytest.mark.parametrize("failure", ["ok", *FAILURES])
async def test_log_lines_carry_no_url(
    build: Build,
    receiver: Receiver,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: str,
) -> None:
    url = receiver.url() if failure == "ok" else await arrange(failure, receiver, monkeypatch)
    env = await build(family_room={"url": url, "on_failure": "abort" if failure == "refused" else "continue"})
    caplog.set_level(logging.DEBUG)  # every logger, httpx and httpcore included
    with contextlib.suppress(ApiError):
        await env.svc.launch(req())
    ours = [r for r in caplog.records if r.name == "cartridge.hook"]
    assert len(ours) == 1 and ours[0].getMessage().startswith("family-room: pre-launch hook")
    assert not [r for r in caplog.records if r.name.startswith(("httpx", "httpcore"))]
    formatter = RedactingFormatter("%(levelname)s %(name)s: %(message)s", addresses=False)
    for record in caplog.records:
        line = formatter.format(record)
        assert SECRET not in line and "/api/webhook" not in line, line
        assert record.exc_info is None or record.name != "cartridge.hook"


async def test_unrelated_httpx_logging_is_not_muted(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    logging.getLogger("httpx").info("HTTP Request: GET https://thumbnails.example.com/x")
    assert [r.getMessage() for r in caplog.records if r.name == "httpx"]


def test_registered_url_is_redacted_from_any_log_line() -> None:
    url = "https://hub.example.com/api/webhook/abc-redact-me"
    remember_secret(url)
    record = logging.LogRecord(
        "x", logging.ERROR, __file__, 1, "boom %s and POST %s", (url, "/api/webhook/abc-redact-me"), None
    )
    line = RedactingFormatter("%(message)s", addresses=False).format(record)
    assert "abc-redact-me" not in line
