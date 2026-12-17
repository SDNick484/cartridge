"""Playwright harness: a real `cartridge simulate` process per run, driven through Chromium (sync API)."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from playwright.sync_api import Browser, BrowserContext, Page, sync_playwright

START_TIMEOUT = 40.0


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class Server:
    def __init__(
        self,
        directory: Path,
        extra_entry: str | None = None,
        pre_launch: dict[str, Any] | None = None,
        settings: dict[str, str] | None = None,
        simulate: tuple[str, ...] = (),
    ) -> None:
        """`extra_entry` is one more devices.yaml line (e.g. a misconfigured device) served beside the simulated two.

        `pre_launch` is a pre_launch block given to family-room. `settings` are env settings for the server.
        `simulate` are more `cartridge simulate` options (e.g. `--arcade`).
        """
        self.port = _free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self._log = (directory / "server.log").open("wb")
        self._fakes: subprocess.Popen[str] | None = None
        plain = extra_entry is None and pre_launch is None
        if plain:
            cmd = [sys.executable, "-m", "cartridge.cli", "simulate", "--dir", str(directory), *simulate]
            env = {**os.environ, **settings} if settings else None
        else:
            cmd, env = self._with_extra(directory, extra_entry, pre_launch)
        self._proc = subprocess.Popen(
            [*cmd, "--lan-bind", f"127.0.0.1:{self.port}"] if plain else cmd,
            stdout=subprocess.DEVNULL,
            stderr=self._log,
            env=env,
        )
        self._wait_ready()

    def _with_extra(
        self, directory: Path, extra_entry: str | None, pre_launch: dict[str, Any] | None
    ) -> tuple[list[str], dict[str, str]]:
        """Fakes on their own process, then `serve` over a devices file with the extra entry appended."""
        self._fakes = subprocess.Popen(
            [sys.executable, "-m", "cartridge.cli", "simulate", "--dir", str(directory), "--fakes-only"],
            stdout=subprocess.PIPE,
            stderr=self._log,
            text=True,
        )
        assert self._fakes.stdout is not None
        devices_file = Path(self._fakes.stdout.readline().strip())
        if pre_launch is not None:
            doc = yaml.safe_load(devices_file.read_text(encoding="utf-8"))
            next(d for d in doc["devices"] if d["name"] == "family-room")["pre_launch"] = pre_launch
            devices_file.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
        if extra_entry is not None:
            with devices_file.open("a", encoding="utf-8") as f:
                f.write(extra_entry + "\n")
        env = {
            **os.environ,
            "REMOTE_ENABLED": "0",
            "DATA_DIR": str(directory / "data"),
            "DEVICES_FILE": str(devices_file),
            "LAN_BIND": f"127.0.0.1:{self.port}",
        }
        return [sys.executable, "-m", "cartridge.cli", "serve"], env

    def _wait_ready(self) -> None:
        deadline = time.monotonic() + START_TIMEOUT
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                raise RuntimeError(f"simulator exited early with code {self._proc.returncode}")
            try:
                with urllib.request.urlopen(f"{self.url}/healthz", timeout=1) as r:
                    if r.status == 200 and self._synced():
                        return
            except (urllib.error.URLError, OSError):
                pass
            time.sleep(0.2)
        self.stop()
        raise RuntimeError("simulator did not become ready")

    def _synced(self) -> bool:
        """Every device that can sync has finished one: `synced` in /api/config is true after the first alone."""
        with urllib.request.urlopen(f"{self.url}/api/devices", timeout=2) as r:
            devices = [d for d in json.load(r) if d["state"] != "misconfigured"]
        return bool(devices) and all(d["sync"] is not None and d["sync"]["last_good_at"] for d in devices)

    def stop(self) -> None:
        for proc in (self._proc, self._fakes):
            if proc is None:
                continue
            proc.terminate()
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        self._log.close()


@pytest.fixture(scope="session")
def server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """Read-only tests share this one; tests that launch use `fresh_server`."""
    s = Server(tmp_path_factory.mktemp("sim"))
    yield s.url
    s.stop()


@pytest.fixture
def fresh_server(tmp_path: Path) -> Iterator[str]:
    s = Server(tmp_path)
    yield s.url
    s.stop()


@pytest.fixture
def ribbon_server(tmp_path: Path) -> Iterator[str]:
    """Two of the simulator's three systems on the ribbon (the ids are matched without regard to case)."""
    s = Server(tmp_path, settings={"RIBBON_SYSTEMS": "genesis, SNES"})
    yield s.url
    s.stop()


@pytest.fixture
def arcade_server(tmp_path: Path) -> Iterator[str]:
    """The simulator plus arcade-cabinet: Arcade games with genres, players, years and boards."""
    s = Server(tmp_path, simulate=("--arcade",))
    yield s.url
    s.stop()


@pytest.fixture
def misconfigured_server(tmp_path: Path) -> Iterator[str]:
    """The two simulated devices plus `cabinet`, which names a platform Cartridge doesn't know."""
    s = Server(tmp_path, extra_entry="- {name: cabinet, label: Cabinet, host: 192.0.2.15, platform: retropie}")
    yield s.url
    s.stop()


@pytest.fixture
def unanswered_hook_server(tmp_path: Path) -> Iterator[str]:
    """family-room has a pre-launch hook (on_failure: continue) pointed at a port nobody listens on."""
    s = Server(tmp_path, pre_launch={"url": f"http://127.0.0.1:{_free_port()}/hook/e2e"})
    yield s.url
    s.stop()


@pytest.fixture(scope="session")
def browser() -> Iterator[Browser]:
    with sync_playwright() as p:
        b = p.chromium.launch()
        yield b
        b.close()


@pytest.fixture
def open_page(browser: Browser) -> Iterator[Callable[..., Page]]:
    """Factory: open_page(url, width=412, height=915, init_script=None) -> Page that records console problems."""
    contexts: list[BrowserContext] = []

    def make(url: str, width: int = 412, height: int = 915, init_script: str | None = None) -> Page:
        ctx = browser.new_context(viewport={"width": width, "height": height})
        contexts.append(ctx)
        if init_script:
            ctx.add_init_script(init_script)
        page = ctx.new_page()
        problems: list[str] = []
        page.on("console", lambda m: problems.append(m.text) if m.type in ("error", "warning") else None)
        page.on("pageerror", lambda e: problems.append(str(e)))
        page.problems = problems  # type: ignore[attr-defined]
        page.goto(url)
        return page

    yield make
    for ctx in contexts:
        ctx.close()
