import pytest

from ycomputer_use.inputs import combo_blocked, parse_combo, parse_sequence


def test_simple_combos():
    assert parse_combo("ctrl+s") == [0x11, ord("S")]
    assert parse_combo("Ctrl+Shift+S") == [0x11, 0x10, ord("S")]
    assert parse_combo("alt+f4") == [0x12, 0x73]
    assert parse_combo("enter") == [0x0D]
    assert parse_combo("win+r") == [0x5B, ord("R")]


def test_modifier_order_is_normalised():
    assert parse_combo("shift+ctrl+tab") == [0x11, 0x10, 0x09]


def test_plus_key():
    vks = parse_combo("ctrl++")
    assert vks[0] == 0x11 and len(vks) >= 2


def test_sequences():
    assert parse_sequence("ctrl+a, delete") == [[0x11, ord("A")], [0x2E]]
    assert parse_sequence("tab tab enter") == [[0x09], [0x09], [0x0D]]


def test_unknown_key():
    with pytest.raises(ValueError):
        parse_combo("ctrl+notakey")


def test_two_main_keys_rejected():
    with pytest.raises(ValueError):
        parse_combo("a+b")


def test_desktop_switching_shortcuts_are_blocked():
    assert combo_blocked(parse_combo("win+tab"))
    assert combo_blocked(parse_combo("win+ctrl+left"))
    assert combo_blocked(parse_combo("ctrl+win+right"))
    assert combo_blocked(parse_combo("win+ctrl+d"))
    assert combo_blocked(parse_combo("win+ctrl+f4"))
    assert not combo_blocked(parse_combo("win+r"))
    assert not combo_blocked(parse_combo("ctrl+tab"))
