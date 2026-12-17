"""System icons (spec 10): the bundled drawings, and the pictures someone drops in on their own install.

``ICON_FILES`` maps a system id to a file under ``static/icons/``; an id that is not in it gets ``generic.svg``,
so a system never shows a broken image. A file named ``<system id>.png`` or ``.webp`` in ``<data dir>/icons``
replaces the bundled icon for that system. The folder is optional and Cartridge never creates or writes it.
An override is matched by exact system id, is at most 256 KB, and is checked by its file signature (SVG is not
accepted). A file that fails a check is ignored, with one log line that names the system and never the path.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

GENERIC = "generic.svg"
STATIC_PREFIX = "/static/icons/"
MAX_BYTES = 256 * 1024

# System id -> bundled file. Several ids may share a drawing.
ICON_FILES: dict[str, str] = {
    "SNES": "snes.svg",
    "Genesis": "genesis.svg",
    "NES": "nes.svg",
    "GBA": "gba.svg",
    "Gameboy": "gameboy.svg",
    "GameboyColor": "gameboy.svg",
    "MasterSystem": "mastersystem.svg",
    "GameGear": "gamegear.svg",
    "TurboGrafx16": "turbografx16.svg",
    "PSX": "psx.svg",
    "Nintendo64": "n64.svg",
    "Atari2600": "atari2600.svg",
    "NeoGeo": "neogeo.svg",
    "Arcade": "arcade.svg",
}

# Only plain ids can name a file: nothing here can reach outside the folder.
_SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_PNG = b"\x89PNG\r\n\x1a\n"
_TYPES = {"png": "image/png", "webp": "image/webp"}


def bundled_icon(system_id: str) -> str:
    """The bundled file name for a system: its own drawing, else the generic one."""
    return ICON_FILES.get(system_id, GENERIC)


def _signature_type(head: bytes) -> str | None:
    if head.startswith(_PNG):
        return "image/png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return None


@dataclass(frozen=True)
class IconFile:
    path: Path  # never leaves this module
    content_type: str
    version: str  # changes when the file does: the URL suffix and the ETag


class IconStore:
    """Looks up the user's own icons. Reads the folder on demand, so a picture dropped in shows without a restart."""

    def __init__(self, folder: Path) -> None:
        self._folder = folder
        self._memo: dict[Path, tuple[tuple[int, int], IconFile | None]] = {}

    def find(self, system_id: str) -> IconFile | None:
        """The override for a system, or None. Rejections are logged once per version of the file."""
        if not _SAFE_ID.fullmatch(system_id):
            return None
        for ext in ("png", "webp", "svg"):
            path = self._folder / f"{system_id}.{ext}"
            try:
                st = path.stat()
            except OSError:
                continue
            key = (st.st_mtime_ns, st.st_size)
            memo = self._memo.get(path)
            if memo is None or memo[0] != key:
                memo = (key, self._inspect(system_id, ext, path, st.st_size, key))
                self._memo[path] = memo
            if memo[1] is not None:
                return memo[1]
        return None

    def _inspect(self, system_id: str, ext: str, path: Path, size: int, key: tuple[int, int]) -> IconFile | None:
        def ignore(why: str) -> None:
            log.warning("Ignoring the custom icon for system %s: %s.", system_id, why)

        if ext == "svg":
            ignore("SVG is not accepted, use PNG or WebP")
            return None
        if not path.is_file():
            ignore("it is not a regular file")
            return None
        if size > MAX_BYTES:
            ignore(f"it is larger than {MAX_BYTES // 1024} KB")
            return None
        try:
            with path.open("rb") as handle:
                head = handle.read(12)
        except OSError:
            ignore("it can't be read")
            return None
        if _signature_type(head) != _TYPES[ext]:
            ignore(f"its contents are not a {ext.upper()} image")
            return None
        return IconFile(path, _TYPES[ext], f"{key[0]:x}-{key[1]:x}")

    def read(self, system_id: str) -> tuple[bytes, IconFile] | None:
        """The override's bytes, checked again after reading; None when there is none or it changed meanwhile."""
        icon = self.find(system_id)
        if icon is None:
            return None
        try:
            with icon.path.open("rb") as handle:
                body = handle.read(MAX_BYTES + 1)
        except OSError:
            return None
        if len(body) > MAX_BYTES or _signature_type(body[:12]) != icon.content_type:
            return None
        return body, icon

    def url(self, system_id: str) -> str:
        """Where the browser gets this system's icon: the override route when there is one, else the bundled file."""
        icon = self.find(system_id)
        if icon is not None:
            return f"/icons/{system_id}?v={icon.version}"
        return STATIC_PREFIX + bundled_icon(system_id)
