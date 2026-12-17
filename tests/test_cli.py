import asyncio
import json
import os
import signal
import socket
import sys
import uuid
from pathlib import Path

import httpx
import pytest
import yaml

from cartridge.cli import main
from cartridge.db import Database
from cartridge.sim.harness import Simulation
from cartridge.sim.hook_receiver import HookReceiver

pytestmark = pytest.mark.anyio

TIMEOUT = 20


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def cli_env(tmp_path: Path, **extra: str) -> dict[str, str]:
    own = ("CF_ACCESS", "REMOTE_", "LAN_", "DEVICES_", "DATA_", "RIBBON_")
    env = {k: v for k, v in os.environ.items() if not k.startswith(own)}
    env.update({"DATA_DIR": str(tmp_path / "data"), "PYTHONUNBUFFERED": "1", **extra})
    return env


async def start_cli(*args: str, env: dict[str, str]) -> asyncio.subprocess.Process:
    return await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "cartridge.cli",
        *args,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )


async def run_cli(*args: str, env: dict[str, str]) -> tuple[int, str, str]:
    proc = await start_cli(*args, env=env)
    out, err = await asyncio.wait_for(proc.communicate(), TIMEOUT)
    assert proc.returncode is not None
    return proc.returncode, out.decode(), err.decode()


async def test_serve_refuses_remote_without_access_settings(tmp_path: Path) -> None:
    code, out, err = await run_cli("serve", env=cli_env(tmp_path, REMOTE_ENABLED="1"))
    assert code == 2
    assert "CF_ACCESS_TEAM_DOMAIN" in err
    assert out == ""


async def test_serve_is_the_default_subcommand(tmp_path: Path) -> None:
    code, _, err = await run_cli(env=cli_env(tmp_path, REMOTE_ENABLED="1"))
    assert code == 2 and "CF_ACCESS_TEAM_DOMAIN" in err


async def test_serve_refuses_unreadable_devices_file(tmp_path: Path) -> None:
    env = cli_env(tmp_path, REMOTE_ENABLED="0", DEVICES_FILE=str(tmp_path / "missing.yaml"))
    code, _, err = await run_cli("serve", env=env)
    assert code == 2 and "missing.yaml" in err


def devices_with_bad_entry(sim: Simulation, tmp_path: Path) -> Path:
    doc = yaml.safe_load(sim.devices_yaml())
    doc["devices"].insert(1, {"name": "Bad Name", "host": "192.0.2.9"})
    path = tmp_path / "devices.yaml"
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    return path


async def test_check_reports_problem_and_online_devices(sim: Simulation, tmp_path: Path) -> None:
    path = devices_with_bad_entry(sim, tmp_path)
    code, out, _ = await run_cli("check", env=cli_env(tmp_path, REMOTE_ENABLED="0", DEVICES_FILE=str(path)))
    assert code == 1
    assert "Bad Name: name must be 1–32 characters from [a-z0-9-]." in out
    assert "family-room: online" in out and "office: online" in out


async def test_check_reports_bad_access_settings_like_serve(sim: Simulation, tmp_path: Path) -> None:
    path = sim.write_devices(tmp_path / "devices.yaml")
    env = cli_env(
        tmp_path,
        REMOTE_ENABLED="1",
        CF_ACCESS_TEAM_DOMAIN="https://x.example.com/foo",
        CF_ACCESS_AUD="aud",
        DEVICES_FILE=str(path),
    )
    code, out, _ = await run_cli("check", env=env)
    assert code == 1 and "CF_ACCESS_TEAM_DOMAIN must be a hostname" in out
    code, _, err = await run_cli("serve", env=env)
    assert code == 2 and "CF_ACCESS_TEAM_DOMAIN must be a hostname" in err


async def test_check_creates_nothing_without_a_database(sim: Simulation, tmp_path: Path) -> None:
    path = sim.write_devices(tmp_path / "devices.yaml")
    code, out, _ = await run_cli("check", env=cli_env(tmp_path, REMOTE_ENABLED="0", DEVICES_FILE=str(path)))
    assert code == 0, out
    assert "no database yet" in out
    assert not (tmp_path / "data").exists()


async def test_check_leaves_an_existing_database_untouched(sim: Simulation, tmp_path: Path) -> None:
    path = sim.write_devices(tmp_path / "devices.yaml")
    db = Database.open(tmp_path / "data" / "cartridge.db")
    db.close()
    db_file = tmp_path / "data" / "cartridge.db"
    before = (db_file.stat().st_mtime_ns, db_file.read_bytes(), sorted(p.name for p in db_file.parent.iterdir()))
    code, out, _ = await run_cli("check", env=cli_env(tmp_path, REMOTE_ENABLED="0", DEVICES_FILE=str(path)))
    assert code == 0 and "database: ok" in out
    after = (db_file.stat().st_mtime_ns, db_file.read_bytes(), sorted(p.name for p in db_file.parent.iterdir()))
    assert after == before


async def test_check_passes_when_everything_is_fine(sim: Simulation, tmp_path: Path) -> None:
    path = sim.write_devices(tmp_path / "devices.yaml")
    code, out, _ = await run_cli("check", env=cli_env(tmp_path, REMOTE_ENABLED="0", DEVICES_FILE=str(path)))
    assert code == 0, out
    assert "no database yet" in out


async def test_check_names_a_ribbon_id_no_device_reports(sim: Simulation, tmp_path: Path) -> None:
    path = sim.write_devices(tmp_path / "devices.yaml")
    env = cli_env(tmp_path, REMOTE_ENABLED="0", DEVICES_FILE=str(path), RIBBON_SYSTEMS="snes,Sega32,nes,psx")
    code, out, _ = await run_cli("check", env=env)
    assert code == 0, out  # advice, not a failure: the device may not have the system yet
    (line,) = [ln for ln in out.splitlines() if ln.startswith("RIBBON_SYSTEMS names systems no device reports")]
    assert "sega32, psx." in line
    assert "The ids that exist are: Genesis, NES, SNES." in line
    assert "snes," not in line.split("The ids")[0]  # the ids that do exist are not named as missing


async def test_check_is_quiet_when_every_ribbon_id_exists(sim: Simulation, tmp_path: Path) -> None:
    path = sim.write_devices(tmp_path / "devices.yaml")
    env = cli_env(tmp_path, REMOTE_ENABLED="0", DEVICES_FILE=str(path), RIBBON_SYSTEMS="SNES, genesis")
    code, out, _ = await run_cli("check", env=env)
    assert code == 0, out
    assert "RIBBON_SYSTEMS" not in out
    assert "systems: Genesis, NES, SNES" in out  # the ids to put in the setting


def ribbon_line(out: str) -> str:
    (line,) = [ln for ln in out.splitlines() if ln.startswith("ribbon:")]
    return line


async def test_check_says_which_ribbon_is_in_effect(sim: Simulation, tmp_path: Path) -> None:
    path = sim.write_devices(tmp_path / "devices.yaml")
    env = cli_env(tmp_path, REMOTE_ENABLED="0", DEVICES_FILE=str(path), RIBBON_SYSTEMS="snes,genesis")
    _, out, _ = await run_cli("check", env=env)
    assert ribbon_line(out) == "ribbon: the default from the config file (snes, genesis); none is chosen in the browser"
    _, out, _ = await run_cli("check", env=cli_env(tmp_path, REMOTE_ENABLED="0", DEVICES_FILE=str(path)))
    assert "the default from the config file (every system)" in ribbon_line(out)

    db = Database.open(tmp_path / "data" / "cartridge.db")
    db.set_setting("ribbon", ["NES", "Saturn"], "2026-11-07T10:00:00Z")
    db.close()
    db_file = tmp_path / "data" / "cartridge.db"
    before = (db_file.stat().st_mtime_ns, db_file.read_bytes())
    code, out, _ = await run_cli("check", env=env)
    assert code == 0, out
    assert ribbon_line(out) == (
        "ribbon: chosen in the browser (nes, saturn); the setting in the config file is only the default"
    )
    # a stored ribbon is what is checked against the devices' systems, not RIBBON_SYSTEMS
    (line,) = [ln for ln in out.splitlines() if "names a system no device reports" in ln]
    assert line.startswith("The ribbon chosen in the browser names a system no device reports: saturn.")
    assert (db_file.stat().st_mtime_ns, db_file.read_bytes()) == before  # check only reads

    db = Database.open(db_file)
    db.set_setting("ribbon", [], "2026-11-07T10:00:00Z")
    db.close()
    _, out, _ = await run_cli("check", env=env)
    assert "ribbon: chosen in the browser (every system)" in ribbon_line(out)


async def test_serve_refuses_a_malformed_ribbon(tmp_path: Path) -> None:
    code, out, err = await run_cli("serve", env=cli_env(tmp_path, REMOTE_ENABLED="0", RIBBON_SYSTEMS="SNES,,PSX"))
    assert code == 2 and "RIBBON_SYSTEMS has an empty item" in err and out == ""


async def test_check_says_what_to_do_about_a_corrupt_database(sim: Simulation, tmp_path: Path) -> None:
    path = sim.write_devices(tmp_path / "devices.yaml")
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "cartridge.db").write_bytes(b"this is not a database" * 100)
    code, out, _ = await run_cli("check", env=cli_env(tmp_path, REMOTE_ENABLED="0", DEVICES_FILE=str(path)))
    assert code == 1
    assert f"delete or restore {tmp_path / 'data' / 'cartridge.db'}; Cartridge rebuilds it on the next sync" in out


async def test_sync_one_device(sim: Simulation, tmp_path: Path) -> None:
    path = sim.write_devices(tmp_path / "devices.yaml")
    env = cli_env(tmp_path, REMOTE_ENABLED="0", DEVICES_FILE=str(path))
    code, out, _ = await run_cli("sync", "--device", "office", env=env)
    assert code == 0, out
    assert "office: ok" in out and "family-room" not in out


async def test_sync_all_and_unknown_device(sim: Simulation, tmp_path: Path) -> None:
    path = sim.write_devices(tmp_path / "devices.yaml")
    env = cli_env(tmp_path, REMOTE_ENABLED="0", DEVICES_FILE=str(path))
    code, out, _ = await run_cli("sync", env=env)
    assert code == 0 and "family-room: ok" in out and "office: ok" in out
    code, out, _ = await run_cli("sync", "--device", "nope", env=env)
    assert code == 1 and "nope" in out


async def test_sync_exits_1_when_a_device_is_down(sim: Simulation, tmp_path: Path) -> None:
    path = sim.write_devices(tmp_path / "devices.yaml")
    sim.devices[1].fake.refuse = True
    env = cli_env(tmp_path, REMOTE_ENABLED="0", DEVICES_FILE=str(path))
    code, out, _ = await run_cli("sync", env=env)
    assert code == 1 and "family-room: ok" in out and "office: failed" in out


def test_bad_arguments_use_argparse_exit_code() -> None:
    with pytest.raises(SystemExit) as exc:
        main(["frobnicate"])
    assert exc.value.code == 2


async def test_simulate_serves_games_and_stops_on_sigterm(tmp_path: Path) -> None:
    port = free_port()
    proc = await start_cli(
        "simulate", "--dir", str(tmp_path / "sim"), "--lan-bind", f"127.0.0.1:{port}", env=cli_env(tmp_path)
    )
    try:
        assert proc.stdout is not None
        banner = await asyncio.wait_for(proc.stdout.readline(), 10)
        assert banner.decode().strip() == f"Cartridge simulator: http://127.0.0.1:{port}/"
        total = 0
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
            for _ in range(200):
                try:
                    total = (await client.get("/api/games")).json()["total"]
                except (httpx.TransportError, KeyError, ValueError):
                    total = 0
                if total:
                    break
                await asyncio.sleep(0.05)
        assert total > 0
        assert (tmp_path / "sim" / "devices.yaml").exists()
        proc.send_signal(signal.SIGTERM)
        assert await asyncio.wait_for(proc.wait(), 8) == 0
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


async def test_simulate_batocera_adds_a_batocera_device(tmp_path: Path) -> None:
    proc = await start_cli(
        "simulate", "--fakes-only", "--batocera", "--dir", str(tmp_path / "sim"), env=cli_env(tmp_path)
    )
    try:
        assert proc.stdout is not None
        line = (await asyncio.wait_for(proc.stdout.readline(), 10)).decode().strip()
        entries = yaml.safe_load(Path(line).read_text(encoding="utf-8"))["devices"]
        assert [(e["name"], e["platform"]) for e in entries] == [
            ("family-room", "mister"),
            ("office", "mister"),
            ("game-room", "batocera"),
        ]
        proc.send_signal(signal.SIGINT)
        assert await asyncio.wait_for(proc.wait(), 8) == 0
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


async def test_simulate_fakes_only_prints_path_and_waits(tmp_path: Path) -> None:
    proc = await start_cli("simulate", "--fakes-only", "--dir", str(tmp_path / "sim"), env=cli_env(tmp_path))
    try:
        assert proc.stdout is not None
        line = (await asyncio.wait_for(proc.stdout.readline(), 10)).decode().strip()
        assert line == str(tmp_path / "sim" / "devices.yaml") and Path(line).exists()
        await asyncio.sleep(0.2)
        assert proc.returncode is None
        proc.send_signal(signal.SIGINT)
        assert await asyncio.wait_for(proc.wait(), 8) == 0
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


async def test_simulate_pre_launch_hook_prints_each_event(tmp_path: Path) -> None:
    port = free_port()
    proc = await start_cli(
        "simulate",
        "--pre-launch-hook",
        "--dir",
        str(tmp_path / "sim"),
        "--lan-bind",
        f"127.0.0.1:{port}",
        env=cli_env(tmp_path, ART_ONLINE="0"),
    )
    try:
        assert proc.stdout is not None
        banner = await asyncio.wait_for(proc.stdout.readline(), 10)
        assert banner.decode().startswith("Cartridge simulator:")
        note = (await asyncio.wait_for(proc.stdout.readline(), 10)).decode()
        assert "Pre-launch hook" in note and "family-room" in note
        devices = yaml.safe_load((tmp_path / "sim" / "devices.yaml").read_text())["devices"]
        hooked = {d["name"]: d.get("pre_launch") for d in devices}
        assert hooked["office"] is None and hooked["family-room"]["url"].startswith("http://127.0.0.1:")
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
            games: list[dict[str, str]] = []
            for _ in range(200):
                try:
                    games = (await client.get("/api/games?device=family-room")).json()["games"]
                except (httpx.TransportError, KeyError, ValueError):
                    games = []
                if games:
                    break
                await asyncio.sleep(0.05)
            game = games[0]
            body = {"device": "family-room", "game": game["id"], "replace": True, "request_id": str(uuid.uuid4())}
            r = await client.post("/api/launch", json=body, headers={"X-Cartridge": "1"})
            assert r.status_code == 200 and "note" not in r.json()
        line = (await asyncio.wait_for(proc.stdout.readline(), 10)).decode()
        assert line.startswith("pre-launch hook: ")
        event = json.loads(line.removeprefix("pre-launch hook: "))
        assert event["event"] == "pre_launch" and event["device"] == "family-room"
        assert event["game"]["title"] == game["title"]
        proc.send_signal(signal.SIGTERM)
        assert await asyncio.wait_for(proc.wait(), 8) == 0
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


async def test_check_validates_pre_launch_but_never_calls_it(sim: Simulation, tmp_path: Path) -> None:
    receiver = HookReceiver(on_event=lambda _event: None)
    await receiver.start()
    try:
        sim.pre_launch["family-room"] = {"url": receiver.url, "wait_seconds": 1}
        sim.pre_launch["office"] = {"url": "ftp://hub.example.com/check-secret", "on_failure": "abort"}
        path = sim.write_devices(tmp_path / "devices.yaml")
        code, out, err = await run_cli("check", env=cli_env(tmp_path, REMOTE_ENABLED="0", DEVICES_FILE=str(path)))
        assert code == 1
        assert "pre_launch url must be an http:// or https:// URL" in out
        assert "family-room: online" in out
        assert receiver.events == []
        assert receiver.path not in out + err and "check-secret" not in out + err
    finally:
        await receiver.stop()
