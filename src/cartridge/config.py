"""Settings (env) and the device list (YAML), validated into frozen values.

A bad device entry never stops the others: it becomes a DeviceProblem the UI shows on a card.
"""

from __future__ import annotations

import ipaddress
import re
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml

from .errors import ConfigError

NAME_RE = re.compile(r"^[a-z0-9-]{1,32}$")
HOST_RE = re.compile(
    r"^(?=.{1,253}$)[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
PLATFORMS = ("mister", "batocera")
# Where Batocera keeps its system folders (/userdata/roms/<folder>/...), so a Batocera device's rel_path comes from
# its absolute paths by default (spec 6.2). ASSUMPTION Z-BATO-SEARCH: its media.search paths sit under this root.
BATOCERA_STRIP_PREFIXES = ("/userdata/roms",)
PRE_LAUNCH_KEYS = ("url", "wait_seconds", "on_failure")
PRE_LAUNCH_MAX_WAIT = 30
_KEY_RE = re.compile(r"^[a-z_]{1,32}$")  # an unknown key is named in the sentence only if it looks like a key


@dataclass(frozen=True)
class PreLaunchHook:
    """The optional webhook sent before a launch (spec 7.3). The URL is a credential: it is kept out of repr."""

    url: str = field(repr=False)
    wait_seconds: float = 0
    on_failure: Literal["continue", "abort"] = "continue"


@dataclass(frozen=True)
class DeviceConfig:
    name: str
    label: str
    model: str
    platform: Literal["mister", "batocera"]
    transport: Literal["zaparoo"]
    host: str
    port: int = 7497
    auth: Literal["legacy"] = "legacy"
    strip_prefixes: tuple[str, ...] = ()
    pre_launch: PreLaunchHook | None = None
    include_systems: tuple[str, ...] = ()


@dataclass(frozen=True)
class DeviceProblem:
    index: int
    name: str | None  # set only when the name is valid and unique, so the card can be keyed by it
    label: str
    sentence: str


@dataclass(frozen=True)
class Devices:
    devices: tuple[DeviceConfig, ...]
    problems: tuple[DeviceProblem, ...]


@dataclass(frozen=True)
class Settings:
    lan_bind: tuple[str, int]
    lan_hosts: frozenset[str] | None
    remote_enabled: bool
    remote_bind: tuple[str, int]
    cf_access_team_domain: str | None
    cf_access_aud: tuple[str, ...]
    remote_allowed_emails: frozenset[str]
    data_dir: Path
    devices_file: Path
    art_online: bool
    sync_interval_hours: float
    log_level: str
    ribbon_systems: tuple[str, ...] = ()  # lower-case system ids in ribbon order; empty = every system


def parse_bind(text: str, default_port: int) -> tuple[str, int]:
    """Accept `host:port`, `[v6]:port`, or a bare host (including a bare v6 address)."""
    text = text.strip()
    host, port_text = text, None
    if text.startswith("["):
        end = text.find("]")
        if end < 0:
            raise ConfigError(f"'{text}' isn't a valid bind address; use host:port or [v6]:port.")
        host = text[1:end]
        tail = text[end + 1 :]
        if tail:
            if not tail.startswith(":"):
                raise ConfigError(f"'{text}' isn't a valid bind address; use host:port or [v6]:port.")
            port_text = tail[1:]
    elif text.count(":") == 1:
        host, port_text = text.split(":")
    if not host:
        raise ConfigError(f"'{text}' has no host; use host:port.")
    port = default_port
    if port_text is not None:
        try:
            port = int(port_text)
        except ValueError:
            raise ConfigError(f"'{text}' has a port that isn't a number; use 1–65535.") from None
    if not 1 <= port <= 65535:
        raise ConfigError(f"'{text}' has a port outside 1–65535.")
    return host, port


def _valid_host(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return HOST_RE.fullmatch(host) is not None
    return True


def _csv(text: str) -> list[str]:
    return [p.strip() for p in text.split(",") if p.strip()]


RIBBON_ID_MAX = 64


def parse_ribbon(text: str) -> tuple[str, ...]:
    """The ribbon's system ids from RIBBON_SYSTEMS: lower-cased, spaces trimmed, duplicates dropped, order kept."""
    if not text.strip():
        return ()
    ids: list[str] = []
    for item in (part.strip() for part in text.split(",")):
        if not item:
            raise ConfigError(
                "RIBBON_SYSTEMS has an empty item (a doubled or trailing comma?); "
                "list system ids separated by commas, such as SNES,Genesis,PSX."
            )
        if len(item) > RIBBON_ID_MAX or not item.isprintable() or any(c.isspace() for c in item):
            raise ConfigError(
                "RIBBON_SYSTEMS has an item that isn't a system id (no spaces or control characters, "
                f"up to {RIBBON_ID_MAX} characters); list ids separated by commas, such as SNES,Genesis,PSX."
            )
        if item.lower() not in ids:
            ids.append(item.lower())
    return tuple(ids)


def load_settings(env: Mapping[str, str]) -> Settings:
    problems: list[str] = []

    def bind(name: str, default: str, port: int) -> tuple[str, int]:
        try:
            return parse_bind(env.get(name, default), port)
        except ConfigError as e:
            problems.append(f"{name}: {e}")
            return parse_bind(default, port)

    def flag(name: str, default: str) -> bool:
        raw = env.get(name, default).strip().lower()
        if raw in ("1", "true"):
            return True
        if raw in ("0", "false"):
            return False
        problems.append(f"{name} is '{env[name]}'; use 1 or 0.")
        return default == "1"

    lan_bind = bind("LAN_BIND", "0.0.0.0:8770", 8770)
    remote_bind = bind("REMOTE_BIND", "127.0.0.1:8771", 8771)
    remote_enabled = flag("REMOTE_ENABLED", "1")
    art_online = flag("ART_ONLINE", "1")

    interval = 6.0
    try:
        interval = float(env.get("SYNC_INTERVAL_HOURS", "6"))
        if not interval > 0:
            raise ValueError
    except ValueError:
        problems.append(f"SYNC_INTERVAL_HOURS is '{env.get('SYNC_INTERVAL_HOURS')}'; use a number of hours above 0.")
        interval = 6.0

    log_level = env.get("LOG_LEVEL", "INFO").strip().upper()
    if log_level not in LOG_LEVELS:
        problems.append(f"LOG_LEVEL is '{env.get('LOG_LEVEL')}'; use one of {', '.join(LOG_LEVELS)}.")
        log_level = "INFO"

    team = env.get("CF_ACCESS_TEAM_DOMAIN", "").strip() or None
    aud = tuple(_csv(env.get("CF_ACCESS_AUD", "")))
    if remote_enabled and not (team and aud):
        problems.append(
            "REMOTE_ENABLED is on but CF_ACCESS_TEAM_DOMAIN and CF_ACCESS_AUD aren't both set; "
            "set them to your Cloudflare Access values, or set REMOTE_ENABLED=0 to run LAN-only."
        )

    ribbon: tuple[str, ...] = ()
    try:
        ribbon = parse_ribbon(env.get("RIBBON_SYSTEMS", ""))
    except ConfigError as e:
        problems.append(str(e))

    hosts_raw = env.get("LAN_HOSTS", "").strip()
    lan_hosts = frozenset(h.lower() for h in _csv(hosts_raw)) if hosts_raw else None

    if problems:
        raise ConfigError(" ".join(problems))
    return Settings(
        lan_bind=lan_bind,
        lan_hosts=lan_hosts,
        remote_enabled=remote_enabled,
        remote_bind=remote_bind,
        cf_access_team_domain=team,
        cf_access_aud=aud,
        remote_allowed_emails=frozenset(e.lower() for e in _csv(env.get("REMOTE_ALLOWED_EMAILS", ""))),
        data_dir=Path(env.get("DATA_DIR", "/var/lib/cartridge")),
        devices_file=Path(env.get("DEVICES_FILE", "/etc/cartridge/devices.yaml")),
        art_online=art_online,
        sync_interval_hours=interval,
        log_level=log_level,
        ribbon_systems=ribbon,
    )


def _entry_label(index: int, raw: object) -> str:
    if isinstance(raw, dict):
        for key in ("label", "name"):
            val = raw.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return f"entry #{index + 1}"


def _text(value: object) -> str:
    """A setting as text; blank or null (`label:` with nothing after it) is empty, never the string 'None'."""
    return "" if value is None else str(value).strip()


def _hook_url_ok(url: str) -> bool:
    if not url.isprintable() or any(c.isspace() for c in url):
        return False
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port  # raises ValueError for a port that isn't a number in 0-65535
    except ValueError:
        return False
    host = parts.hostname
    return parts.scheme in ("http", "https") and port != 0 and host is not None and _valid_host(host)


def _check_pre_launch(label: str, raw: object) -> tuple[PreLaunchHook | None, list[str]]:
    """Validate the optional pre_launch block. No sentence ever quotes the URL or a value: they may be secret."""
    if raw is None:
        return None, []
    if not isinstance(raw, dict):
        return None, [f"{label}: pre_launch must be a mapping with url, and optionally wait_seconds and on_failure."]
    errs: list[str] = []
    unknown = [k for k in raw if k not in PRE_LAUNCH_KEYS]
    if unknown:
        named = sorted(k for k in unknown if isinstance(k, str) and _KEY_RE.fullmatch(k))
        what = ", ".join(named) if len(named) == len(unknown) else f"{len(unknown)} unknown keys"
        errs.append(f"{label}: pre_launch has settings it doesn't know ({what}); use url, wait_seconds and on_failure.")
    url = raw.get("url")
    if not isinstance(url, str) or not url.strip():
        errs.append(f"{label}: pre_launch needs a url starting with http:// or https://.")
    elif not _hook_url_ok(url.strip()):
        errs.append(f"{label}: pre_launch url must be an http:// or https:// URL with a valid host.")
    wait = raw.get("wait_seconds", 0)
    if isinstance(wait, bool) or not isinstance(wait, int | float) or not 0 <= wait <= PRE_LAUNCH_MAX_WAIT:
        errs.append(f"{label}: pre_launch wait_seconds must be a number from 0 to {PRE_LAUNCH_MAX_WAIT}.")
    on_failure = raw.get("on_failure", "continue")
    if on_failure not in ("continue", "abort"):
        errs.append(f"{label}: pre_launch on_failure must be continue or abort.")
    if errs:
        return None, errs
    assert isinstance(url, str)
    return PreLaunchHook(url=url.strip(), wait_seconds=float(wait), on_failure=on_failure), []


def _check_entry(label: str, raw: dict[str, Any], seen: set[str]) -> tuple[DeviceConfig | None, list[str], str | None]:
    """Return (device if clean, sentences, name if valid and unique)."""
    errs: list[str] = []
    name = raw.get("name")
    good_name: str | None = None
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        errs.append(f"{label}: name must be 1–32 characters from [a-z0-9-].")
    elif name in seen:
        errs.append(f"{label}: the name '{name}' is already used by an earlier entry; give each device its own name.")
    else:
        good_name = name

    host = raw.get("host")
    if not isinstance(host, str) or not _valid_host(host):
        errs.append(f"{label}: host must be an IP address or a hostname.")

    port = raw.get("port", 7497)
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        errs.append(f"{label}: port must be a number in 1–65535.")

    platform = raw.get("platform", "mister")
    if platform not in PLATFORMS:
        errs.append(f"{label}: platform '{platform}' isn't known; use mister or batocera.")
    transport = raw.get("transport", "zaparoo")
    if transport != "zaparoo":
        errs.append(f"{label}: transport '{transport}' isn't known; use zaparoo.")
    auth = raw.get("auth", "legacy")
    if auth == "paired":
        errs.append(f"{label}: auth: paired isn't implemented yet; use legacy.")
    elif auth != "legacy":
        errs.append(f"{label}: auth '{auth}' isn't known; use legacy.")

    # A Batocera device without the key gets Batocera's ROM root; an explicit list (even empty) is kept as given.
    default_prefixes = list(BATOCERA_STRIP_PREFIXES) if platform == "batocera" else []
    prefixes = raw.get("strip_prefixes", default_prefixes)
    if not isinstance(prefixes, list) or not all(isinstance(p, str) and p.startswith("/") for p in prefixes):
        errs.append(f"{label}: strip_prefixes must be a list of absolute paths starting with /.")
        prefixes = []

    pre_launch, hook_errs = _check_pre_launch(label, raw.get("pre_launch"))
    errs.extend(hook_errs)

    include = raw.get("include_systems", [])
    if not isinstance(include, list) or not all(isinstance(i, str) and i.strip() for i in include):
        errs.append(f"{label}: include_systems must be a list of system ids, such as [Script].")
        include = []

    label_text = _text(raw.get("label")) or name
    model = _text(raw.get("model"))
    if errs or good_name is None:
        return None, errs, good_name
    return (
        DeviceConfig(
            name=good_name,
            label=str(label_text),
            model=model,
            platform="batocera" if platform == "batocera" else "mister",
            transport="zaparoo",
            host=str(host),
            port=port,
            auth="legacy",
            strip_prefixes=tuple(prefixes),
            pre_launch=pre_launch,
            include_systems=tuple(i.strip() for i in include),
        ),
        errs,
        good_name,
    )


def load_devices(path: Path) -> Devices:
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as e:
        raise ConfigError(f"The device file {path} isn't UTF-8 text; save it as UTF-8.") from e
    except OSError as e:
        raise ConfigError(f"Can't read the device file {path}: {e.strerror or e}.") from e
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as e:
        # Not str(e): its snippet quotes the offending line, which may hold a pre-launch URL (a credential).
        mark = getattr(e, "problem_mark", None)
        where = f" at line {mark.line + 1}, column {mark.column + 1}" if mark is not None else ""
        problem = getattr(e, "problem", None) or "it couldn't be parsed"
        raise ConfigError(f"The device file {path} isn't valid YAML{where}: {problem}.") from None
    entries = doc.get("devices") if isinstance(doc, dict) else None
    if not isinstance(entries, list):
        raise ConfigError(f"The device file {path} needs a top-level 'devices:' list.")

    devices: list[DeviceConfig] = []
    problems: list[DeviceProblem] = []
    seen: set[str] = set()
    for index, raw in enumerate(entries):
        label = _entry_label(index, raw)
        if not isinstance(raw, dict):
            problems.append(DeviceProblem(index, None, label, f"{label}: each device must be a mapping of settings."))
            continue
        device, errs, good_name = _check_entry(label, raw, seen)
        if good_name is not None:
            seen.add(good_name)
        if device is not None:
            devices.append(device)
        else:
            problems.append(DeviceProblem(index, good_name, label, " ".join(errs)))
    return Devices(tuple(devices), tuple(problems))
