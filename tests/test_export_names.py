"""The names a bulk export writes, which a bulk import finds its files by."""

from __future__ import annotations

import pytest

from celpix.project.workspace import (
    Entry,
    EntryKind,
    entry_export_name,
    export_basename,
)


def _slice(name: str, path: str = "/rom/game.sfc") -> Entry:
    return Entry(name=name, kind=EntryKind.SLICE, path=path)


@pytest.mark.parametrize(
    ("name", "written"),
    [
        ("Title", "Title"),
        ("CON", "CON_"),
        ("nul", "nul_"),
        ("Lpt1", "Lpt1_"),
        ("com¹", "com¹_"),
        ("aux.old.v2", "aux_.old.v2"),  # Windows stops at the first dot
        ("_con_", "con_"),  # trimming the ends is what makes it one
        ("console", "console"),
        ("com0", "com0"),
        ("ends in dots. . ", "ends_in_dots"),
        ("ドラクエ", "ドラクエ"),
        ("cafe\u0301", "caf\u00e9"),
        ('a/b\\c:d*?"<>|', "a_b_c_d"),
        ("???", "export"),
    ],
)
def test_a_name_is_safe_on_every_platform(name, written) -> None:
    assert entry_export_name(_slice(name)) == written


def test_the_prefix_decides_whether_a_slice_names_a_device() -> None:
    assert export_basename(_slice("con")) == "game_con"
    assert export_basename(_slice("map", "/rom/con.v1.sfc")) == "con_.v1_map"


def test_names_that_differ_in_case_get_two_files() -> None:
    from celpix.ui.main_window import MainWindow

    entries = [_slice(name) for name in ("Title", "title", "TITLE")]
    named = MainWindow._export_names(entries, entry_export_name)
    assert [base for _entry, base in named] == ["Title", "title_2", "TITLE_3"]
