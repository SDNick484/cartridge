"""Versions of a game (spec 6.2): which catalog entries are one game, which one is its tile, and their labels.

A game id still names one file. Grouping is a layer above it: entries of one system whose titles match
once normalized are one group (``group_key``). Within a group, ``arrange`` decides which members the
launch sheet offers, in what order, which of them is the primary member (the group's tile), and the
label that tells each one apart. Everything here is pure, so a re-sync of the same files gives the
same answer. A label comes from the file name only (never a folder), so it can't carry a path.
"""

from __future__ import annotations

import base64
import hashlib
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath

ALTERNATES_FOLDER = "_alternatives"  # MiSTer's folder of alternative arcade sets, under the Arcade folder
_TAG = re.compile(r"\(([^()]*)\)|\[([^\[\]]*)\]")
_EXTENSION = re.compile(r"\.[A-Za-z0-9]{1,5}$")
_DISC = re.compile(r"\bdis[ck]\s*(\d+)", re.IGNORECASE)
_SPACES = re.compile(r"\s+")
_EDGE = " -_.,"
# Preferred regions for the primary member, best first; anything else ranks after them.
_REGIONS = (
    frozenset({"usa", "us", "u", "america"}),
    frozenset({"world", "w"}),
    frozenset({"europe", "eu", "eur", "e"}),
    frozenset({"japan", "jp", "jpn", "j"}),
)


def group_title(title: str) -> str:
    """The title a group is keyed by: tags in brackets dropped, case and accents folded, spaces collapsed."""
    t = _TAG.sub(" ", title)
    t = unicodedata.normalize("NFKD", t.casefold())
    t = "".join(c for c in t if not unicodedata.combining(c))
    return _SPACES.sub(" ", t).strip()


def group_key(system_id: str, title: str) -> str:
    """The group of a game: the same 16 characters for every entry of one system with the same title."""
    digest = hashlib.sha256((system_id + "\0" + group_title(title)).encode("utf-8")).digest()
    return base64.b32encode(digest[:10]).decode("ascii").lower()


def _stem(rel_path: str) -> str:
    name = PurePosixPath(rel_path).name if rel_path else ""
    return _EXTENSION.sub("", name)


def file_tokens(rel_path: str, title: str) -> list[str]:
    """What the file name says beside the title: the parts in brackets, each comma-separated part on its own.

    ``Chrono Cross (USA) (Disc 2).chd`` gives ``["USA", "Disc 2"]``. A name with no brackets gives what
    follows the title, if the name starts with it. Only the last path segment is read.
    """
    stem = _stem(rel_path)
    tokens = [
        part.strip()
        for match in _TAG.finditer(stem)
        for part in (match.group(1) if match.group(1) is not None else match.group(2)).split(",")
    ]
    tokens = [t for t in tokens if t]
    if tokens or not title:
        return tokens
    if stem[: len(title)].casefold() == title.casefold():
        rest = stem[len(title) :].strip(_EDGE)
        return [rest] if rest else []
    return []


def file_label(rel_path: str, title: str) -> str:
    """A member's own label, before the group trims what all members share ("" when the name says nothing)."""
    return ", ".join(file_tokens(rel_path, title))


def is_alternate(rel_path: str) -> bool:
    """Under an ``_alternatives`` folder (the file name itself doesn't count)."""
    return any(seg.casefold() == ALTERNATES_FOLDER for seg in rel_path.split("/")[:-1])


def disc_number(tokens: Sequence[str]) -> int:
    for token in tokens:
        if m := _DISC.search(token):
            return int(m.group(1))
    return 0


def region_rank(tokens: Sequence[str]) -> int:
    """0 for USA, then World, Europe and Japan; len(_REGIONS) when no token names one of them."""
    best = len(_REGIONS)
    for token in tokens:
        words = token.casefold().split()
        word = words[0] if words else ""
        for rank, names in enumerate(_REGIONS):
            if word in names:
                best = min(best, rank)
    return best


@dataclass(frozen=True)
class Member:
    id: str
    title: str
    rel_path: str  # system-relative; server-only, read here for the file name and the alternates folder
    present: bool  # present on at least one device


@dataclass(frozen=True)
class Placement:
    label: str
    rank: int | None  # position among the offered members, 0 = primary; None when not offered

    @property
    def primary(self) -> bool:
        return self.rank == 0


def member_order(m: Member) -> tuple[bool, int, int, int, str, str]:
    """Primary first: not an alternate, lowest disc, preferred region, shortest path, then path order."""
    tokens = file_tokens(m.rel_path, m.title)
    return (is_alternate(m.rel_path), disc_number(tokens), region_rank(tokens), len(m.rel_path), m.rel_path, m.id)


def arrange(members: Sequence[Member]) -> dict[str, Placement]:
    """Place every member of one group.

    Offered: the members present on some device (all of them when none is), minus any whose own label
    repeats a better-placed member's (the same file in a second folder). The first offered member is the
    primary. Labels drop the parts every offered member shares ("USA, Disc 2" becomes "Disc 2"), unless
    that would leave one of them empty; a member whose name says nothing is labelled with its title.
    """
    ordered = sorted(members, key=member_order)
    pool = [m for m in ordered if m.present] or ordered
    offered: list[Member] = []
    labels_seen: set[str] = set()
    for m in pool:
        key = file_label(m.rel_path, m.title).casefold()
        if key not in labels_seen:
            labels_seen.add(key)
            offered.append(m)
    tokens = {m.id: file_tokens(m.rel_path, m.title) for m in members}
    shown = {m.id: tokens[m.id] for m in offered}
    if len(offered) > 1:
        common = set.intersection(*({t.casefold() for t in tokens[m.id]} for m in offered))
        trimmed = {m.id: [t for t in tokens[m.id] if t.casefold() not in common] for m in offered}
        if all(trimmed.values()):
            shown = trimmed
    rank = {m.id: i for i, m in enumerate(offered)}
    return {m.id: Placement(", ".join(shown.get(m.id, tokens[m.id])) or m.title, rank.get(m.id)) for m in members}
