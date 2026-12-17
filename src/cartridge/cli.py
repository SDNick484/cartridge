"""Command line: serve (default), check, sync and simulate (spec 5, 9.4).

``serve`` runs the LAN and remote apps as two uvicorn servers in one event loop. Configuration that
would leave the server open or unusable is refused up front with a sentence and exit code 2.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import signal
import sqlite3
import sys
import time
from collections.abc import Callable, Coroutine, Generator, Mapping, Sequence
from pathlib import Path
from typing import Any

import uvicorn
from starlette.types import ASGIApp

from cartridge import __version__
from cartridge.access import AccessVerifier, policy_from_settings
from cartridge.catalog import RIBBON_KEY
from cartridge.config import LOG_LEVELS, Devices, Settings, load_devices, load_settings
from cartridge.core import Background, build_core, close_core, database_path
from cartridge.errors import ConfigError
from cartridge.logsafe import setup_logging
from cartridge.registry import DeviceRegistry
from cartridge.sim.harness import Simulation
from cartridge.sim.hook_receiver import HookReceiver
from cartridge.targets.base import TargetError
from cartridge.web.lan import build_lan_app, default_lan_hosts
from cartridge.web.remote import build_remote_app

log = logging.getLogger(__name__)

DEFAULT_SIM_BIND = "127.0.0.1:8770"
SETTLE_SECONDS = 5.0
SERVER_STOP_SECONDS = 10.0


class _Server(uvicorn.Server):
    """uvicorn's own signal capture would fight over two servers and re-raise the signal; `_wait_for_stop` owns them."""

    @contextlib.contextmanager
    def capture_signals(self) -> Generator[None, None, None]:
        yield


LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
LOG_DATEFMT = "%Y-%m-%dT%H:%M:%SZ"  # UTC, ISO 8601, to the second
# Per-request client lines (one "HTTP Request: GET ... 404" per artwork miss) are DEBUG noise at INFO.
QUIET_CLIENT_LOGGERS = ("httpx", "httpcore")
UVICORN_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access", "uvicorn.asgi")


def _setup_logging(env: Mapping[str, str]) -> None:
    level_name = env.get("LOG_LEVEL", "INFO").strip().upper()
    level = getattr(logging, level_name if level_name in LOG_LEVELS else "INFO")
    # logsafe takes the format as an argument; it has no date format, so the handler's formatter is
    # set here: UTC, so a line can be matched against the device's clock and the other servers' logs.
    setup_logging(level, fmt=LOG_FORMAT)
    for handler in logging.getLogger().handlers:
        if handler.formatter is not None:
            handler.formatter.converter = time.gmtime
            handler.formatter.datefmt = LOG_DATEFMT
    for name in QUIET_CLIENT_LOGGERS:
        logging.getLogger(name).setLevel(logging.NOTSET if level <= logging.DEBUG else logging.WARNING)
    # uvicorn's loggers go to the root handler only, so each line is written once.
    for name in UVICORN_LOGGERS:
        logger = logging.getLogger(name)
        logger.handlers.clear()
        logger.propagate = True


def _stop_event() -> asyncio.Event:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    return stop


def _load(env: Mapping[str, str]) -> tuple[Settings, Devices]:
    settings = load_settings(env)
    return settings, load_devices(settings.devices_file)


def _db_advice(settings: Settings, why: Exception) -> str:
    path = database_path(settings)
    unopenable = isinstance(why, sqlite3.OperationalError) and ("unable to open" in str(why) or "readonly" in str(why))
    if isinstance(why, OSError) or unopenable:
        return f"Can't use {settings.data_dir} ({why}): check that it exists and is writable by the service user."
    return f"The database can't be used ({why}): delete or restore {path}; Cartridge rebuilds it on the next sync."


def _check_database(settings: Settings) -> bool:
    """Read-only: `check` must not create or migrate anything (it may run as a different user than the service)."""
    path = database_path(settings)
    if not path.exists():
        print("database: no database yet; it is created on the first serve or sync")
        return True
    try:
        # With no WAL file nothing is pending, and immutable stops SQLite creating -wal/-shm files for the reader.
        mode = "mode=ro" if path.with_name(path.name + "-wal").exists() else "mode=ro&immutable=1"
        conn = sqlite3.connect(f"{path.as_uri()}?{mode}", uri=True)
        try:
            verdict = conn.execute("PRAGMA quick_check").fetchone()
        finally:
            conn.close()
        if verdict is None or verdict[0] != "ok":
            raise sqlite3.DatabaseError("its integrity check failed")
    except (sqlite3.Error, OSError) as exc:
        print(_db_advice(settings, exc))
        return False
    print("database: ok")
    return True


async def _settle(registry: DeviceRegistry) -> None:
    """Wait (briefly) until every device has had its first connection attempt."""
    for _ in range(int(SETTLE_SECONDS / 0.05)):
        if all(registry.status(n).state != "connecting" for n in registry.names()):
            return
        await asyncio.sleep(0.05)


# -- serve ---------------------------------------------------------------------------------------


async def _serve(env: Mapping[str, str]) -> int:
    settings, devices = _load(env)
    # Built before anything starts, so bad Access settings refuse the whole server.
    verifier = AccessVerifier(policy_from_settings(settings)) if settings.remote_enabled else None
    try:
        core = await build_core(settings, devices)
    except (sqlite3.Error, OSError) as exc:
        print(_db_advice(settings, exc), file=sys.stderr)
        return 1
    try:
        Background(core).start()
        hosts = settings.lan_hosts or default_lan_hosts(settings.lan_bind[0])
        apps: list[tuple[ASGIApp, tuple[str, int]]] = [(build_lan_app(core, hosts), settings.lan_bind)]
        if verifier is not None:
            apps.append((build_remote_app(core, verifier), settings.remote_bind))
        servers = [
            _Server(
                uvicorn.Config(
                    app,
                    host=host,
                    port=port,
                    lifespan="off",
                    log_config=None,
                    access_log=False,
                    timeout_graceful_shutdown=5,
                )
            )
            for app, (host, port) in apps
        ]
        stop = _stop_event()
        failed = False

        async def run(server: _Server) -> None:
            nonlocal failed
            try:
                await server.serve()
            except SystemExit:  # uvicorn exits instead of raising when it can't bind
                log.error(
                    "Could not listen on %s:%s; is the port already in use?", server.config.host, server.config.port
                )
                failed = True
            stop.set()

        runs = [asyncio.create_task(run(s)) for s in servers]
        log.info("Cartridge %s listening on %s.", __version__, ", ".join(f"{h}:{p}" for _, (h, p) in apps))
        await stop.wait()
        core.hub.close()  # first, so open SSE streams end and the servers can drain
        for server in servers:
            server.should_exit = True
        await asyncio.wait(runs, timeout=SERVER_STOP_SECONDS)
        return 1 if failed else 0
    finally:
        await close_core(core)  # stops Background first


def _cmd_serve(env: Mapping[str, str]) -> int:
    try:
        return asyncio.run(_serve(env))
    except ConfigError as exc:
        print(exc, file=sys.stderr)
        return 2


# -- check and sync ------------------------------------------------------------------------------


async def _check(env: Mapping[str, str]) -> int:
    settings, devices = _load(env)
    ok = True
    for problem in devices.problems:
        print(problem.sentence)
        ok = False
    if settings.remote_enabled:
        try:
            policy_from_settings(settings)
        except ConfigError as exc:
            print(exc)
            ok = False
    registry = DeviceRegistry(devices)
    await registry.start()
    try:
        await _settle(registry)
        reported: set[str] = set()
        for name in registry.names():
            target = registry.target(name)
            if target is None:
                continue  # misconfigured: its sentence is printed above
            status = registry.status(name)
            print(f"{name}: {status.state}" + (f" - {status.message}" if status.message else ""))
            ok = ok and status.online
            if status.online:
                with contextlib.suppress(TargetError):  # the system list is advice; an unanswered read just skips it
                    reported.update(s.system_id for s in await target.systems())
        _check_ribbon(settings, reported)
    finally:
        await registry.close()
    ok = _check_database(settings) and ok
    return 0 if ok else 1


def _stored_ribbon(settings: Settings) -> tuple[str, ...] | None:
    """The ribbon chosen in the browser, read without creating or migrating anything; None when there is none
    (or no database yet, or one from before the settings table)."""
    path = database_path(settings)
    if not path.exists():
        return None
    try:
        mode = "mode=ro" if path.with_name(path.name + "-wal").exists() else "mode=ro&immutable=1"
        conn = sqlite3.connect(f"{path.as_uri()}?{mode}", uri=True)
        try:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (RIBBON_KEY,)).fetchone()
        finally:
            conn.close()
        stored = None if row is None else json.loads(row[0])
    except (sqlite3.Error, OSError, ValueError):
        return None
    if isinstance(stored, list) and all(isinstance(i, str) for i in stored):
        return tuple(i.lower() for i in stored)
    return None


def _check_ribbon(settings: Settings, reported: set[str]) -> None:
    """Which ribbon is in effect, the ids the devices report, and a line naming any ribbon id none of them does
    (not a failure)."""
    stored = _stored_ribbon(settings)
    if stored is not None:
        shown = ", ".join(stored) if stored else "every system"
        print(f"ribbon: chosen in the browser ({shown}); the setting in the config file is only the default")
        ribbon, source = stored, "The ribbon chosen in the browser"
    else:
        shown = ", ".join(settings.ribbon_systems) if settings.ribbon_systems else "every system"
        print(f"ribbon: the default from the config file ({shown}); none is chosen in the browser")
        ribbon, source = settings.ribbon_systems, "RIBBON_SYSTEMS"
    if not reported:
        return
    ids = ", ".join(sorted(reported, key=str.lower))
    print(f"systems: {ids}")
    known = {r.lower() for r in reported}
    missing = [r for r in ribbon if r not in known]
    if missing:
        noun = "a system" if len(missing) == 1 else "systems"
        print(f"{source} names {noun} no device reports: {', '.join(missing)}. The ids that exist are: {ids}.")


async def _sync(env: Mapping[str, str], only: str | None) -> int:
    settings, devices = _load(env)
    print("Note: sync writes the database; run it as the service user.")
    core = await build_core(settings, devices)
    try:
        await _settle(core.registry)
        names = [only] if only else core.registry.names()
        failed = False
        for name in names:
            if core.registry.target(name) is None:
                info = core.registry.info(name)
                print(f"{name}: {info.problem if info and info.problem else 'not a configured device'}")
                failed = True
                continue
            result = await core.catalog.sync(name)
            if result.status == "ok":
                print(f"{name}: ok ({result.seen} seen, {result.added} added, {result.missing} missing)")
            else:
                print(f"{name}: failed - {result.error}")
                failed = True
        return 1 if failed else 0
    finally:
        await close_core(core)


def _run_guarded(make: Callable[[], Coroutine[Any, Any, int]]) -> int:
    try:
        return asyncio.run(make())
    except ConfigError as exc:
        print(exc, file=sys.stderr)
    except (sqlite3.Error, OSError) as exc:
        print(f"{exc}", file=sys.stderr)
    return 1


# -- simulate ------------------------------------------------------------------------------------


async def _simulate(
    directory: Path,
    fakes_only: bool,
    lan_bind: str,
    env: Mapping[str, str],
    pre_launch_hook: bool = False,
    batocera: bool = False,
    arcade: bool = False,
) -> int:
    directory.mkdir(parents=True, exist_ok=True)
    sim = Simulation(directory)
    receiver = HookReceiver() if pre_launch_hook else None
    try:
        await sim.add("family_room")
        await sim.add("office")
        if batocera:
            await sim.add("game_room")
        if arcade:
            await sim.add("arcade_cabinet")
        if receiver is not None:
            await receiver.start()
            sim.pre_launch["family-room"] = {"url": receiver.url}
        hook_note = "Pre-launch hook: each one family-room sends is printed here." if receiver else None
        devices_file = sim.write_devices(directory / "devices.yaml")
        if fakes_only:
            stop = _stop_event()
            print(devices_file, flush=True)
            if hook_note:
                print(hook_note, flush=True)
            await stop.wait()
            return 0
        merged = {
            **env,
            "REMOTE_ENABLED": env.get("REMOTE_ENABLED", "0"),
            "DATA_DIR": str(directory / "data"),
            "DEVICES_FILE": str(devices_file),
            "LAN_BIND": lan_bind,
        }
        print(f"Cartridge simulator: http://{lan_bind}/", flush=True)
        if hook_note:
            print(hook_note, flush=True)
        return await _serve(merged)
    finally:
        await sim.stop()
        if receiver is not None:
            await receiver.stop()


# -- entry point ---------------------------------------------------------------------------------


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cartridge", description="Browser game launcher for MiSTer and Batocera devices."
    )
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("serve", help="run the web apps (the default)")
    sub.add_parser("check", help="check the configuration, each device and the database")
    sync = sub.add_parser("sync", help="sync device catalogs now")
    sync.add_argument("--device", help="sync only this device")
    sim = sub.add_parser("simulate", help="run simulated devices and a server pointed at them")
    sim.add_argument("--dir", default="./sim-data", type=Path, help="where to keep the simulator's files")
    sim.add_argument("--fakes-only", action="store_true", help="start only the fake devices and print the devices file")
    sim.add_argument("--lan-bind", default=DEFAULT_SIM_BIND, metavar="HOST:PORT")
    sim.add_argument(
        "--pre-launch-hook", action="store_true", help="give family-room a pre-launch hook and print each one it sends"
    )
    sim.add_argument("--batocera", action="store_true", help="also simulate a Batocera machine (game-room)")
    sim.add_argument(
        "--arcade", action="store_true", help="also simulate a MiSTer with arcade games and boards (arcade-cabinet)"
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    env = os.environ
    _setup_logging(env)
    command = args.command or "serve"
    if command == "serve":
        return _cmd_serve(env)
    if command == "check":
        return _run_guarded(lambda: _check(env))
    if command == "sync":
        return _run_guarded(lambda: _sync(env, args.device))
    try:
        return asyncio.run(
            _simulate(
                args.dir,
                args.fakes_only,
                args.lan_bind,
                env,
                args.pre_launch_hook,
                batocera=args.batocera,
                arcade=args.arcade,
            )
        )
    except ConfigError as exc:
        print(exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
