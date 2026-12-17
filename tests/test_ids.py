from cartridge.ids import game_id, is_game_id, rel_path_from_abs, sort_title, strip_system_prefix


def test_game_id_shape() -> None:
    gid = game_id("SNES", "Super Metroid (USA).sfc")
    assert is_game_id(gid)
    assert len(gid) == 16


def test_same_rom_same_id_regardless_of_form() -> None:
    assert game_id("SNES", "a/b.sfc") == game_id("SNES", "/a/b.sfc") == game_id("SNES", "a\\b.sfc")
    assert game_id("SNES", "a//b.sfc") == game_id("SNES", "a/b.sfc")
    assert game_id("SNES", "Façade.sfc") == game_id("SNES", "Façade.sfc")


def test_system_is_part_of_identity() -> None:
    assert game_id("SNES", "x.bin") != game_id("Genesis", "x.bin")


def test_rel_path_from_abs() -> None:
    abs_path = "/media/fat/games/SNES/Sub/a.sfc"
    assert rel_path_from_abs(abs_path, ("/media/fat/games/",)) == "Sub/a.sfc"
    assert rel_path_from_abs(abs_path, ("/media/", "/media/fat/games/")) == "Sub/a.sfc"
    assert rel_path_from_abs(abs_path, ("/userdata/roms/",)) is None
    assert rel_path_from_abs(abs_path, ()) is None


def test_rel_path_from_abs_same_on_both_devices() -> None:
    a = rel_path_from_abs("/media/fat/games/SNES/a.sfc", ("/media/fat/games",))
    b = rel_path_from_abs("/userdata/roms/snes/a.sfc", ("/userdata/roms",))
    assert a == b == "a.sfc"


def test_strip_system_prefix() -> None:
    assert strip_system_prefix("SNES/Sub/a.sfc", "SNES") == "Sub/a.sfc"  # the device's shape
    assert strip_system_prefix("SNES/NAS/Act (USA).zip/Act (USA).sfc", "SNES") == "NAS/Act (USA).zip/Act (USA).sfc"
    assert strip_system_prefix("Sub/a.sfc", "SNES") == "Sub/a.sfc"  # no prefix: accepted as it is
    assert strip_system_prefix("Genesis/a.md", "SNES") == "Genesis/a.md"  # another system's id is not ours to drop
    assert strip_system_prefix("snes/a.sfc", "SNES") == "snes/a.sfc"  # the id is matched exactly
    assert strip_system_prefix("SNES/SNES/a.sfc", "SNES") == "SNES/a.sfc"  # one segment only
    assert strip_system_prefix("SNES.sfc", "SNES") == "SNES.sfc"
    assert strip_system_prefix("/SNES//a.sfc", "SNES") == "a.sfc"  # normalized first
    assert strip_system_prefix("SNES/", "SNES") == ""  # nothing left: the caller treats it as unusable


def test_sort_title() -> None:
    assert sort_title("The Legend of Zelda") == "legend of zelda"
    assert sort_title("A Link to the Past") == "link to the past"
    assert sort_title("Écran") == "ecran"


def test_is_game_id_rejects() -> None:
    for bad in ("ABCDEFGHIJKLMNOP", "a" * 15, "0" * 16, "../../etc/passwd", game_id("SNES", "x") + "\n"):
        assert not is_game_id(bad)
