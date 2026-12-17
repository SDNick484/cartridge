"""Versions of a game (spec 6.2): the group key, the primary member's order and the variant label.

File names are the ones measured on a real MiSTer (issue 8), with paths relative to the system folder.
"""

import pytest

from cartridge.variants import Member, arrange, file_label, group_key, group_title, is_alternate

RAIDEN_MAIN = "Raiden II (US, set 1).mra"
RAIDEN_ALTS = "_alternatives/_Raiden II/"
AERO = "NAS/Aero the Acro-Bat (USA).zip/Aero the Acro-Bat (USA).md"
AERO_DOUBLED = "NAS/genesis/Aero the Acro-Bat (USA).zip/Aero the Acro-Bat (USA).md"


def member(rel_path: str, title: str = "Raiden II", present: bool = True, id: str | None = None) -> Member:
    return Member(id or rel_path, title, rel_path, present)


def test_group_key_ignores_case_accents_spacing_and_tags() -> None:
    assert group_title("  Façade &  Friends  ") == "facade & friends"
    assert group_title("Raiden II (US, set 1) [b]") == "raiden ii"
    assert group_key("Arcade", "Raiden II") == group_key("Arcade", "RAIDEN  II") == group_key("Arcade", "Raiden II (J)")
    assert group_key("Arcade", "Raiden II") != group_key("CPS1", "Raiden II")  # one system per group
    assert group_key("SNES", "The Same") != group_key("SNES", "Same")  # articles are part of the title
    assert len(group_key("PSX", "Chrono Cross")) == 16


@pytest.mark.parametrize(
    ("rel_path", "title", "label"),
    [
        (RAIDEN_MAIN, "Raiden II", "US, set 1"),
        (RAIDEN_ALTS + "Raiden II (Europe 000620).mra", "Raiden II", "Europe 000620"),
        ("NAS/Chrono Cross (USA) (Disc 2).chd", "Chrono Cross", "USA, Disc 2"),
        (AERO, "Aero the Acro-Bat", "USA"),
        ("Sonic the Hedgehog (USA, Europe).md", "Sonic the Hedgehog", "USA, Europe"),
        ("Pac-Man.mra", "Pac-Man", ""),
        ("Super Mario Bros 3 - Rev A.nes", "Super Mario Bros 3", "Rev A"),
        ("Dr. Mario (USA)", "Dr. Mario", "USA"),  # no extension: the dot is part of the name
        ("Something Else.bin", "Other Title", ""),
    ],
)
def test_file_label_comes_from_the_file_name_only(rel_path: str, title: str, label: str) -> None:
    assert file_label(rel_path, title) == label


def test_alternates_folder_is_a_folder_segment() -> None:
    assert is_alternate(RAIDEN_ALTS + "Raiden II (Japan).mra")
    assert not is_alternate(RAIDEN_MAIN)
    assert not is_alternate("_alternatives.mra")  # a file name is not a folder


def test_primary_prefers_the_main_folder_over_alternates() -> None:
    members = [
        member(RAIDEN_ALTS + "Raiden II (Europe 000620).mra"),
        member(RAIDEN_ALTS + "Raiden II (Japan).mra"),
        member(RAIDEN_MAIN),
    ]
    placed = arrange(members)
    assert placed[RAIDEN_MAIN].primary
    assert [p.label for p in sorted(placed.values(), key=lambda p: p.rank or 0)] == [
        "US, set 1",
        "Europe 000620",
        "Japan",
    ]


def test_primary_takes_the_lowest_disc_and_discs_stay_in_order() -> None:
    d2 = member("NAS/Chrono Cross (USA) (Disc 2).chd", "Chrono Cross")
    d1 = member("NAS/Chrono Cross (USA) (Disc 1).chd", "Chrono Cross")
    placed = arrange([d2, d1])
    assert placed[d1.id].primary and placed[d2.id].rank == 1
    assert (placed[d1.id].label, placed[d2.id].label) == ("Disc 1", "Disc 2")  # the shared "USA" is dropped


@pytest.mark.parametrize(
    ("regions", "primary"),
    [
        (("Japan", "Europe", "World", "USA"), "USA"),
        (("Japan", "Europe", "World"), "World"),
        (("Japan", "Europe"), "Europe"),
        (("Brazil", "Japan"), "Japan"),
        (("Brazil", "Korea"), "Korea"),  # neither preferred: the shorter path wins
    ],
)
def test_primary_prefers_usa_then_world_europe_japan(regions: tuple[str, ...], primary: str) -> None:
    members = [member(f"Zoop ({r}).sfc", "Zoop") for r in regions]
    placed = arrange(members)
    assert next(m.id for m in members if placed[m.id].primary) == f"Zoop ({primary}).sfc"


def test_primary_then_shortest_path_then_path_order() -> None:
    longer = member("b/x/Zoop (USA, Europe).sfc", "Zoop", id="1")
    shorter = member("b/Zoop (USA).sfc", "Zoop", id="2")
    assert arrange([longer, shorter])[shorter.id].primary
    a = member("a/Zoop (USA).sfc", "Zoop", id="z")
    b = member("b/Zoop (USA).sfc", "Zoop", id="a")
    assert arrange([b, a])[a.id].primary  # same length: path order, never the input order
    assert arrange([a, b]) == arrange([b, a])


def test_same_label_collapses_to_the_better_placed_member() -> None:
    main = member(AERO, "Aero the Acro-Bat")
    doubled = member(AERO_DOUBLED, "Aero the Acro-Bat")
    placed = arrange([doubled, main])
    assert placed[main.id].primary and placed[doubled.id].rank is None
    alt_copy = member(RAIDEN_ALTS + RAIDEN_MAIN)
    raiden = arrange([alt_copy, member(RAIDEN_MAIN)])
    assert raiden[RAIDEN_MAIN].primary and raiden[alt_copy.id].rank is None


def test_only_present_members_are_offered_unless_none_is() -> None:
    usa = member("Zoop (USA).sfc", "Zoop", present=False)
    eur = member("Zoop (Europe).sfc", "Zoop")
    placed = arrange([usa, eur])
    assert placed[eur.id].primary and placed[usa.id].rank is None
    gone = arrange([usa, member("Zoop (Europe).sfc", "Zoop", present=False)])
    assert gone[usa.id].primary and gone["Zoop (Europe).sfc"].rank == 1


def test_labels_keep_shared_parts_when_trimming_would_empty_one() -> None:
    plain = member("Zoop (USA).sfc", "Zoop")
    rev = member("Zoop (USA) (Rev 1).sfc", "Zoop")
    placed = arrange([plain, rev])
    assert (placed[plain.id].label, placed[rev.id].label) == ("USA", "USA, Rev 1")


def test_a_member_whose_name_says_nothing_is_labelled_with_its_title() -> None:
    plain = member("Pac-Man.mra", "Pac-Man")
    alt = member("_alternatives/_Pac-Man/Pac-Man (Midway, rev 2).mra", "Pac-Man")
    placed = arrange([alt, plain])
    assert placed[plain.id].primary and placed[plain.id].label == "Pac-Man"
    assert placed[alt.id].label == "Midway, rev 2"


def test_labels_never_carry_a_folder() -> None:
    members = [
        member(RAIDEN_MAIN),
        member(RAIDEN_ALTS + "Raiden II.mra"),
        member("NAS/genesis/Raiden II [!].mra"),
    ]
    for placement in arrange(members).values():
        assert "/" not in placement.label and "_alternatives" not in placement.label
        assert "NAS" not in placement.label and "genesis" not in placement.label
