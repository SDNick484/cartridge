"""deploy/app.toml against ha-deploy's contract (docs/contract.md, schema 1), offline.

The CI `release` job runs the real `ha-deploy manifest-check` inside deploy/release/rehearse.sh; this
is the same set of rules the file alone can be checked against, so the local gate needs no network,
plus what this repo promises about the files the manifest names.
"""

import os
import re
import tomllib
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = ROOT / "deploy" / "app.toml"

KNOWN_KEYS = {
    "schema",
    "service_user",
    "services",
    "init_scripts",
    "apk_packages",
    "data_dirs",
    "snapshot_exclude",
    "build",
    "migrate",
    "cron",
    "health_timeout_s",
    "ignore_paths",
}
REQUIRED_KEYS = {"schema", "service_user", "services", "init_scripts", "data_dirs", "build"}
USER_RE = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
SERVICE_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
APK_RE = re.compile(r"[a-z0-9][a-z0-9+._-]{0,63}")
RESERVED_USERS = {"root", "deploy", "deploy-build"}


@pytest.fixture(scope="module")
def manifest() -> dict[str, Any]:
    assert MANIFEST.stat().st_size <= 64 * 1024
    return tomllib.loads(MANIFEST.read_text(encoding="utf-8"))


def is_repo_path(value: object) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and not value.startswith("/")
        and ".." not in value.split("/")
        and value != "."
        and os.path.normpath(value) == value
    )


def is_abs_path(value: object) -> bool:
    return (
        isinstance(value, str)
        and value.startswith("/")
        and ".." not in value.split("/")
        and os.path.normpath(value) == value
    )


def under(path: str, base: str) -> bool:
    return path == base or path.startswith(base.rstrip("/") + "/")


def test_keys(manifest: dict[str, Any]) -> None:
    assert set(manifest) <= KNOWN_KEYS
    assert set(manifest) >= REQUIRED_KEYS
    assert type(manifest["schema"]) is int and manifest["schema"] == 1


def test_service_user_and_services(manifest: dict[str, Any]) -> None:
    user = manifest["service_user"]
    assert USER_RE.fullmatch(user) and user not in RESERVED_USERS
    assert user == "cartridge"  # what install.sh creates, so adopting keeps the same owner on the data
    services = manifest["services"]
    assert services == ["cartridge"]
    assert all(SERVICE_RE.fullmatch(s) for s in services)


def test_init_scripts(manifest: dict[str, Any]) -> None:
    scripts = manifest["init_scripts"]
    assert set(scripts) == set(manifest["services"])  # exactly one per service, no extras
    for path in scripts.values():
        assert is_repo_path(path)
        text = (ROOT / path).read_text(encoding="utf-8")
        assert text.startswith("#!/sbin/openrc-run\n")
        # runs the release under current when there is one, and install.sh's layout otherwise
        assert 'command="/opt/cartridge/current/run.sh"' in text
        assert 'command="/opt/cartridge/run.sh"' in text


def test_packages(manifest: dict[str, Any]) -> None:
    packages = manifest.get("apk_packages", [])
    assert all(isinstance(p, str) and APK_RE.fullmatch(p) for p in packages)
    assert "python3" in packages


def test_data_dirs(manifest: dict[str, Any]) -> None:
    data = manifest["data_dirs"]
    assert data == ["/var/lib/cartridge"]
    for d in data:
        assert is_abs_path(d) and d.startswith("/var/lib/") and len(d) > len("/var/lib/")
    exclude = manifest.get("snapshot_exclude", [])
    for d in exclude:
        assert is_abs_path(d) and any(under(d, base) for base in data)
    assert exclude == ["/var/lib/cartridge/art"]  # the artwork cache, under DATA_DIR (core.py)


def test_build_and_migrate(manifest: dict[str, Any]) -> None:
    build = manifest["build"]
    assert isinstance(build, list) and build and all(isinstance(a, str) and a and "\0" not in a for a in build)
    assert build == ["sh", "deploy/release/build.sh"]
    assert (ROOT / build[1]).is_file()
    assert "migrate" not in manifest  # the database migrates when the server starts


def test_health_timeout(manifest: dict[str, Any]) -> None:
    timeout = manifest.get("health_timeout_s", 60)
    assert type(timeout) is int and 5 <= timeout <= 600


def test_ignore_paths(manifest: dict[str, Any]) -> None:
    paths = manifest.get("ignore_paths", [])
    assert all(is_repo_path(p) for p in paths)
    for p in paths:
        assert (ROOT / p).exists(), f"ignore_paths names {p}, which isn't in the repo"
    # nothing that ships, or that builds or starts what ships, may be skipped
    for shipped in ("src", "pyproject.toml", "deploy"):
        assert not any(under(shipped, p) or under(p, shipped) for p in paths), shipped


def test_no_host_specific_values() -> None:
    text = MANIFEST.read_text(encoding="utf-8")
    assert not re.search(r"\b\d{1,3}(\.\d{1,3}){3}\b", text)  # no addresses
    assert "healthz" not in re.sub(r"#.*", "", text)  # the health URL is the registry's
    assert not re.search(r"(?m)^[^#]*\b[a-z0-9-]+\.(com|net|org|lan|local)\b", text)


def test_build_script_shape() -> None:
    text = (ROOT / "deploy" / "release" / "build.sh").read_text(encoding="utf-8")
    assert "python3 -m venv --copies" in text  # a default venv links outside the tree
    assert 'install -m 0755 deploy/alpine/run.sh "$HADEPLOY_OUT/run.sh"' in text
    assert "COMMIT" not in re.sub(r"(?m)^\s*#.*$", "", text)  # ha-deploy writes it


def test_run_sh_uses_python_m() -> None:
    text = (ROOT / "deploy" / "alpine" / "run.sh").read_text(encoding="utf-8")
    code = re.sub(r"(?m)^\s*#.*$", "", text)
    assert "venv/bin/cartridge" not in code  # a console script records the build-time interpreter path
    assert 'exec "$PYTHON" -m cartridge serve' in code
    assert "/opt/cartridge" not in code  # found beside run.sh, so one script serves both layouts


def test_ci_runs_the_rehearsal() -> None:
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert re.search(r"(?m)^  release:\n", ci)
    assert "sh /src/deploy/release/rehearse.sh" in ci
    rehearse = (ROOT / "deploy" / "release" / "rehearse.sh").read_text(encoding="utf-8")
    assert re.search(r"(?m)^HA_DEPLOY_SHA=[0-9a-f]{40}$", rehearse)  # the deployer, pinned to a full commit
    assert "ha-deploy manifest-check" in rehearse
