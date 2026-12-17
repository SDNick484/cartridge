"""System icons (spec 10): the bundled drawings, and the pictures someone drops in or uploads.

``ICON_FILES`` maps a system id to a file under ``static/icons/``; an id that is not in it gets ``generic.svg``,
so a system never shows a broken image. A file named ``<system id>.png`` or ``.webp`` in ``<data dir>/icons``
replaces the bundled icon for that system. The folder is optional and Cartridge never creates or writes it.
An override is matched by exact system id, is at most 256 KB, and is checked by its file signature (SVG is not
accepted). A file that fails a check is ignored, with one log line that names the system and never the path.

An icon chosen in the browser is stored by ``IconStore.store`` in its own folder under ``<data dir>/uploads`` and
comes first: uploaded, then dropped in, then bundled, then generic. ``remove`` deletes only the uploaded one.
"""

from __future__ import annotations

import contextlib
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


def is_safe_id(system_id: str) -> bool:
    """True when the id can name a file in an icon folder."""
    return _SAFE_ID.fullmatch(system_id) is not None


def signature_type(head: bytes) -> str | None:
    """The image type the first bytes say (PNG or WebP), or None."""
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
    uploaded: bool = False  # chosen in the browser, as opposed to dropped into the folder


class IconStore:
    """Looks up the user's own icons. Reads the folders on demand, so a picture dropped in shows without a restart.

    ``folder`` is the optional one a person fills by hand and Cartridge never writes. ``uploads`` is where icons
    chosen in the browser go; it is created by the first upload and nowhere else.
    """

    def __init__(self, folder: Path, uploads: Path | None = None) -> None:
        self._folder = folder
        self._uploads = uploads
        self._memo: dict[Path, tuple[tuple[int, int], IconFile | None]] = {}

    def find(self, system_id: str) -> IconFile | None:
        """The override for a system, or None: an uploaded one first, then a dropped-in one.

        Rejections are logged once per version of the file.
        """
        if not _SAFE_ID.fullmatch(system_id):
            return None
        if self._uploads is not None:
            found = self._find_in(self._uploads, system_id, ("png", "webp"), True)
            if found is not None:
                return found
        return self._find_in(self._folder, system_id, ("png", "webp", "svg"), False)

    def _find_in(self, folder: Path, system_id: str, exts: tuple[str, ...], uploaded: bool) -> IconFile | None:
        for ext in exts:
            path = folder / f"{system_id}.{ext}"
            try:
                st = path.stat()
            except OSError:
                continue
            key = (st.st_mtime_ns, st.st_size)
            memo = self._memo.get(path)
            if memo is None or memo[0] != key:
                memo = (key, self._inspect(system_id, ext, path, st.st_size, key, uploaded))
                self._memo[path] = memo
            if memo[1] is not None:
                return memo[1]
        return None

    def _inspect(
        self, system_id: str, ext: str, path: Path, size: int, key: tuple[int, int], uploaded: bool = False
    ) -> IconFile | None:
        def ignore(why: str) -> None:
            kind = "uploaded" if uploaded else "custom"
            log.warning("Ignoring the %s icon for system %s: %s.", kind, system_id, why)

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
        if signature_type(head) != _TYPES[ext]:
            ignore(f"its contents are not a {ext.upper()} image")
            return None
        return IconFile(path, _TYPES[ext], f"{key[0]:x}-{key[1]:x}", uploaded)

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
        if len(body) > MAX_BYTES or signature_type(body[:12]) != icon.content_type:
            return None
        return body, icon

    def url(self, system_id: str) -> str:
        """Where the browser gets this system's icon: the override route when there is one, else the bundled file."""
        icon = self.find(system_id)
        if icon is not None:
            return f"/icons/{system_id}?v={icon.version}"
        return STATIC_PREFIX + bundled_icon(system_id)

    def is_upload(self, system_id: str) -> bool:
        """True when the icon in use is one chosen in the browser."""
        icon = self.find(system_id)
        return icon is not None and icon.uploaded

    def store(self, system_id: str, data: bytes, content_type: str) -> None:
        """Keep an icon chosen in the browser (checked by the caller) as the system's own.

        The file name is the system id and the type alone, and the id must pass the safe-id pattern. It is written
        to a temporary file and renamed, and the same id under the other extension is removed. Raises ``OSError``
        when it can't be written, and ``ValueError`` for an id or type that may not name a file.
        """
        ext = {v: k for k, v in _TYPES.items()}.get(content_type)
        if self._uploads is None or ext is None or not is_safe_id(system_id):
            raise ValueError("this icon can't be stored")
        path = self._uploads / f"{system_id}.{ext}"
        tmp = path.with_name(f".{path.name}.tmp")
        try:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            tmp.write_bytes(data)
            tmp.replace(path)
        except OSError:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
            raise
        for other in _TYPES:
            if other != ext:
                with contextlib.suppress(OSError):
                    (self._uploads / f"{system_id}.{other}").unlink(missing_ok=True)

    def remove(self, system_id: str) -> bool:
        """Delete the uploaded icon, and only that one; False when there was none. A dropped-in file or the
        bundled drawing shows again."""
        if self._uploads is None or not is_safe_id(system_id):
            return False
        removed = False
        for ext in _TYPES:
            path = self._uploads / f"{system_id}.{ext}"
            if path.is_file():
                with contextlib.suppress(OSError):
                    path.unlink()
                    removed = True
        return removed
