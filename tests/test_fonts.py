"""The bundled font is a subset (issue #63): it stays small, and it covers what the page itself writes."""

from __future__ import annotations

import html
import re
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "src" / "cartridge" / "static"
FONTS = STATIC / "fonts"
LIMIT = 160 * 1024


def ranges() -> list[tuple[int, int]]:
    """The code points in the recorded subset command."""
    command = (FONTS / "README.md").read_text(encoding="utf-8")
    listed = re.search(r'--unicodes="([^"]+)"', command)
    assert listed, "fonts/README.md records the pyftsubset command"
    out = []
    for part in listed[1].split(","):
        first, _, last = part.removeprefix("U+").partition("-")
        out.append((int(first, 16), int(last or first, 16)))
    return out


def written() -> set[str]:
    """Every printable character the static files show, escapes included."""
    found: set[str] = set()
    for path in STATIC.rglob("*"):
        if path.suffix not in (".css", ".html", ".js"):
            continue
        text = path.read_text(encoding="utf-8")
        found.update(text)
        found.update(chr(int(code, 16)) for code in re.findall(r"\\u([0-9a-fA-F]{4})", text))
        if path.suffix == ".css":
            found.update(chr(int(code, 16)) for code in re.findall(r'content:\s*"\\([0-9a-fA-F]+)', text))
        found.update(html.unescape("".join(re.findall(r"&#?\w+;", text))))
    return {c for c in found if c.isprintable()}


def test_the_font_is_small() -> None:
    assert (FONTS / "InterVariable.woff2").stat().st_size < LIMIT


def test_every_character_the_page_writes_is_in_the_subset() -> None:
    listed = ranges()
    missing = sorted(c for c in written() if not any(a <= ord(c) <= b for a, b in listed))
    assert missing == []
