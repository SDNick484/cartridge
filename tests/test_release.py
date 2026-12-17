"""The pieces ha-deploy's release mode relies on: ``python -m cartridge`` and where COMMIT is found."""

import subprocess
import sys
from pathlib import Path

import pytest

from cartridge.release import commit_file, read_commit

SHA = "0123456789abcdef0123456789abcdef01234567"


def test_python_m_cartridge_reaches_the_cli() -> None:
    r = subprocess.run(
        [sys.executable, "-m", "cartridge", "--help"], capture_output=True, text=True, timeout=60, check=False
    )
    assert r.returncode == 0, r.stderr
    assert r.stdout.startswith("usage: cartridge ")
    for command in ("serve", "check", "sync", "simulate"):
        assert command in r.stdout


def test_python_m_cartridge_passes_the_exit_code() -> None:
    r = subprocess.run([sys.executable, "-m", "cartridge", "nope"], capture_output=True, timeout=60, check=False)
    assert r.returncode == 2  # argparse's usage error, not a crash


def test_commit_file_is_beside_the_venv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "venv").mkdir()
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "venv"))
    assert commit_file() == tmp_path.resolve() / "COMMIT"


def test_commit_file_follows_current_to_its_release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Started as /opt/cartridge/current/venv/bin/python, the process keeps naming the release it started from."""
    release = tmp_path / "releases" / SHA
    (release / "venv").mkdir(parents=True)
    (tmp_path / "current").symlink_to(release)
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "current" / "venv"))
    assert commit_file() == release.resolve() / "COMMIT"


def test_read_commit(tmp_path: Path) -> None:
    path = tmp_path / "COMMIT"
    assert read_commit(path) is None
    path.write_text(f"{SHA}\nexample/cartridge\n")
    assert read_commit(path) == SHA
    path.write_text(SHA)  # no newline at all
    assert read_commit(path) == SHA
    path.write_text("not a commit\n")
    assert read_commit(path) is None
