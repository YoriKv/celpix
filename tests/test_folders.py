"""Folders in the open-entries list: layout, moves, removal, undo snapshots,
dormancy, and the project file's ``folders`` records."""

from __future__ import annotations

import json

import pytest

from celpix.core.capabilities import ContentKind
from celpix.project.projectfile import (
    EntryDictMemo,
    load_project,
    project_dict,
    save_project,
)
from celpix.project.workspace import (
    VIEW_AS_PALETTE_PRESET,
    Entry,
    EntrySession,
    Workspace,
    new_composite,
)


def _workspace(tmp_path) -> tuple[Workspace, Entry, Entry, Entry, Entry, Entry]:
    """Two pixel files, a tilemap file, and two slices of the first file."""
    ws = Workspace()
    a = ws.open_file(str(tmp_path / "a.bin"))
    b = ws.open_file(str(tmp_path / "b.bin"))
    m = ws.open_file(str(tmp_path / "m.map"))
    m.content_kind = ContentKind.TILEMAP
    s1 = ws.add_slice(a.path, "s1", 0x10, 16)
    s2 = ws.add_slice(a.path, "s2", 0x20, 16)
    return ws, a, b, m, s1, s2


def test_layout_puts_folders_first_nests_them_and_falls_back_on_a_scope_mismatch(
    tmp_path,
):
    ws, a, b, m, s1, s2 = _workspace(tmp_path)
    outer = ws.add_folder("outer", section=ContentKind.PIXELS)
    inner = ws.add_folder("inner", parent=outer)
    cuts = ws.add_folder("cuts", anchor=a)
    b.folder = inner
    s2.folder = cuts
    # Filed under Pixels but holding a map: the folder does not fit its scope,
    # so the row shows at the root of Tilemaps and keeps the folder it was given.
    m.folder = outer

    layout = ws.folder_layout_rows()
    assert layout.rows[ContentKind.PIXELS] == [outer, a]
    assert layout.rows[outer] == [inner]
    assert layout.rows[inner] == [b]
    assert layout.rows[a] == [cuts, s1]
    assert layout.rows[cuts] == [s2]
    assert layout.rows[ContentKind.TILEMAP] == [m]
    assert ws.folder_of(m) is None and m.folder is outer
    assert ws.folder_of(b) is inner
    assert layout.folders_in(ContentKind.PIXELS) == [outer, inner]
    assert layout.scope[s2] is a and layout.scope[inner] is ContentKind.PIXELS


def test_moving_rows_in_out_and_between_folders_and_the_two_refusals(tmp_path):
    ws, a, b, m, s1, s2 = _workspace(tmp_path)
    one = ws.add_folder("one", section=ContentKind.PIXELS)
    two = ws.add_folder("two", section=ContentKind.PIXELS)

    # In, last, keeping their own order; a file takes its slices along.
    ws.move_rows([b, a], one, None)
    assert ws.folder_layout_rows().rows[one] == [a, b]
    assert ws.entries == [m, a, s1, s2, b]

    # In front of a folder: first among the destination's entries.
    ws.move_rows([b], two, None)
    ws.move_rows([a], two, None)
    assert ws.folder_layout_rows().rows[two] == [b, a]
    ws.move_rows([a], two, b)
    assert ws.folder_layout_rows().rows[two] == [a, b]

    # A folder into another, placed in front of a sibling folder.
    three = ws.add_folder("three", section=ContentKind.PIXELS)
    ws.move_rows([three], None, one)
    assert ws.folder_layout_rows().rows[ContentKind.PIXELS] == [three, one, two]

    # Out again.
    ws.move_rows([a, b], None, None)
    assert ws.folder_of(a) is None and ws.folder_of(b) is None

    with pytest.raises(ValueError, match="different scopes"):
        ws.move_rows([a, s1], None, None)
    ws.move_rows([two], one, None)
    with pytest.raises(ValueError, match="itself or its contents"):
        ws.move_rows([one], two, None)


def test_removing_a_folder_hands_its_rows_to_its_parent_and_keeps_every_entry(
    tmp_path,
):
    ws, a, b, m, s1, s2 = _workspace(tmp_path)
    outer = ws.add_folder("outer", section=ContentKind.PIXELS)
    inner = ws.add_folder("inner", parent=outer)
    deepest = ws.add_folder("deepest", parent=inner)
    a.folder, b.folder = inner, outer
    before = list(ws.entries)

    ws.remove_folder(inner)
    assert ws.entries == before
    assert a.folder is outer and deepest.parent is outer
    assert ws.folders == [outer, deepest]


def test_a_row_moving_with_its_folder_travels_inside_it(tmp_path):
    # A Shift-range over an expanded folder picks the folder and its rows.
    ws, a, b, m, s1, s2 = _workspace(tmp_path)
    x = ws.add_folder("x", section=ContentKind.PIXELS)
    inner = ws.add_folder("inner", parent=x)
    y = ws.add_folder("y", section=ContentKind.PIXELS)
    ws.move_rows([a], x, None)
    ws.move_rows([b], inner, None)

    ws.move_rows([x, inner, a, b], y, None)
    rows = ws.folder_layout_rows().rows
    assert rows[y] == [x] and rows[x] == [inner, a] and rows[inner] == [b]
    ws.move_rows([x, a], None, None)  # Out of Folder
    assert ws.folder_layout_rows().rows[x] == [inner, a]


def test_ordering_sibling_folders_trades_only_their_own_slots(tmp_path):
    ws, a, *_ = _workspace(tmp_path)
    x = ws.add_folder("x", section=ContentKind.PIXELS)
    cuts = ws.add_folder("cuts", anchor=a)  # another container, between them
    y = ws.add_folder("y", section=ContentKind.PIXELS)
    inner = ws.add_folder("inner", parent=x)
    z = ws.add_folder("z", section=ContentKind.PIXELS)

    assert ws.order_folders([z, x, y])
    assert ws.folders == [z, cuts, x, inner, y]
    assert not ws.order_folders([z, x, y])
    assert ws.folder_layout_rows().rows[ContentKind.PIXELS][:3] == [z, x, y]
    with pytest.raises(ValueError):
        ws.order_folders([x, cuts])
    with pytest.raises(ValueError):
        ws.order_folders([x, inner])


def test_a_snapshot_puts_the_order_the_memberships_and_the_names_back(tmp_path):
    ws, a, b, m, s1, s2 = _workspace(tmp_path)
    keep = ws.add_folder("keep", section=ContentKind.PIXELS)
    snapshot = ws.folder_layout()

    ws.move_rows([a], keep, None)
    extra = ws.add_folder("extra", parent=keep)
    keep.name = "renamed"
    ws.move_rows([extra], None, None)
    ws.remove_folder(keep)

    ws.restore_folder_layout(snapshot)
    assert ws.folders == [keep] and keep.name == "keep" and keep.parent is None
    assert a.folder is None
    assert ws.entries == [a, s1, s2, b, m]


def test_a_snapshot_restores_around_entries_that_came_and_went_outside_undo(
    tmp_path,
):
    # A .pal registered as it is applied joins the list off the undo stack, so
    # an undo after it meets a list the snapshot never saw.
    ws, a, b, m, s1, s2 = _workspace(tmp_path)
    keep = ws.add_folder("keep", section=ContentKind.PIXELS)
    m.folder = None
    snapshot = ws.folder_layout()
    ws.move_rows([a, b], keep, None)
    ws.reorder(b, a)
    assert ws.entries == [m, b, a, s1, s2]
    joined = ws.open_file(str(tmp_path / "x.pal"))  # off the stack, last
    ws.close(m)  # and one the snapshot knows, gone

    ws.restore_folder_layout(snapshot)
    assert ws.entries == [a, s1, s2, b, joined]
    assert a.folder is None and b.folder is None and joined.folder is None
    assert ws.folders == [keep]


def test_a_folder_of_a_closed_row_is_dormant_and_comes_back_with_it(tmp_path):
    ws, a, b, m, s1, s2 = _workspace(tmp_path)
    cuts = ws.add_folder("cuts", anchor=a)
    s1.folder = cuts

    removed = ws.close(a)
    assert cuts in ws.folders  # closing never touches folders
    assert cuts not in ws.folder_layout_rows().container
    assert "folders" not in project_dict(ws, str(tmp_path / "p.celpix"))

    # An undone close puts the very same entries back, in their places.
    for at, entry in enumerate(removed):
        ws.insert(entry, at)
    assert ws.folder_layout_rows().rows[cuts] == [s1]


def test_folders_round_trip_through_the_project_file(tmp_path):
    ws, a, b, m, s1, s2 = _workspace(tmp_path)
    outer = ws.add_folder("outer", section=ContentKind.PIXELS)
    inner = ws.add_folder("inner", parent=outer)
    cuts = ws.add_folder("cuts", anchor=a)
    ws.add_folder("empty", section=ContentKind.TILEMAP)
    b.folder, s2.folder = inner, cuts
    path = tmp_path / "p.celpix"
    save_project(ws, str(path))

    raw = json.loads(path.read_text(encoding="utf-8"))["folders"]
    assert raw == [
        {"name": "outer", "section": "pixels"},
        {"name": "inner", "section": "pixels", "parent": 0, "entries": [3]},
        {"name": "cuts", "anchor": 0, "entries": [2]},
        {"name": "empty", "section": "tilemap"},
    ]
    loaded = load_project(str(path))
    again = Workspace()
    again.replace(loaded.entries, None, loaded.folders)
    la, _l1, l2, lb, _lm = again.entries
    layout = again.folder_layout_rows()
    assert [f.name for f in again.folders] == ["outer", "inner", "cuts", "empty"]
    assert again.folder_of(lb).name == "inner"
    assert again.folder_of(lb).parent.name == "outer"
    assert layout.rows[la][0].name == "cuts" and layout.rows[layout.rows[la][0]] == [l2]
    assert project_dict(again, str(path))["folders"] == raw


def test_a_bad_folder_record_is_dropped_and_its_members_have_no_folder(tmp_path):
    ws, a, b, m, s1, s2 = _workspace(tmp_path)
    path = tmp_path / "p.celpix"
    save_project(ws, str(path))
    document = json.loads(path.read_text(encoding="utf-8"))
    # Entries 0-4 are a, s1, s2, b, m; 5 is a bookmark, which holds no children.
    document["entries"].append({"kind": "bookmark", "name": "mark", "path": "a.bin"})
    document["folders"] = [
        {"name": "good", "section": "pixels", "entries": [3, 99]},
        {"name": "unknown section", "section": "sounds", "entries": [0]},
        {"name": "both", "section": "pixels", "anchor": 0, "entries": [0]},
        {"name": "neither", "entries": [0]},
        {"name": "bad anchor", "anchor": 5, "entries": [0]},
        {"name": "loop a", "section": "pixels", "parent": 6, "entries": [0]},
        {"name": "loop b", "section": "pixels", "parent": 5},
        {"name": "in loop", "section": "pixels", "parent": 5},
        {"name": "other scope", "anchor": 0, "parent": 0, "entries": [1]},
        {"name": 7, "section": "pixels"},
        "not a record",
    ]
    path.write_text(json.dumps(document), encoding="utf-8")

    loaded = load_project(str(path))
    assert [f.name for f in loaded.folders] == ["good"]
    lb = loaded.entries[3]
    assert lb.folder is loaded.folders[0]
    assert all(e.folder is None for e in loaded.entries if e is not lb)


def test_a_composite_filed_with_the_palettes_leaves_its_pixels_folder(tmp_path):
    # The section is the registry's answer, so the folder applies or not by it.
    from celpix.plugins.registry import default_registry

    registry = default_registry()
    ws, *_ = _workspace(tmp_path)
    folder = ws.add_folder("joins", section=ContentKind.PIXELS)
    joined = new_composite("joined", ())
    joined.session = EntrySession("preset.pixel.snes-4bpp", "preset.palette.bgr555")
    ws.insert(joined, len(ws.entries))
    ws.move_rows([joined], folder, None, registry=registry)
    assert ws.folder_of(joined, registry) is folder

    joined.session.pixel_preset_id = VIEW_AS_PALETTE_PRESET
    assert ws.folder_of(joined, registry) is None
    assert ws.folder_layout_rows(registry).container[joined] is ContentKind.PALETTE
    assert joined.folder is folder  # kept, for the switch back


def test_the_memo_reuses_folder_records_until_what_they_read_changes(tmp_path) -> None:
    """The unsaved check's memo hands back the same folder records while the
    layout stands, and after every kind of change answers as a full write does."""
    ws, a, b, _m, s1, s2 = _workspace(tmp_path)
    path = str(tmp_path / "p.celpix")
    top = ws.add_folder("Top", section=ContentKind.PIXELS)
    under = ws.add_folder("Under", anchor=a)
    ws.move_rows([b], top, None)
    ws.move_rows([s1], under, None)
    memo = EntryDictMemo()

    def ask() -> list[dict]:
        records = project_dict(ws, path, memo=memo)["folders"]
        assert records == project_dict(ws, path)["folders"]
        return records

    first = ask()
    assert ask() is first

    seen = [first]
    for change in (
        lambda: setattr(top, "name", "Renamed"),
        lambda: ws.move_rows([s2], under, s1),
        lambda: ws.move_rows([b], None, None),
        lambda: ws.add_folder("Inner", parent=top),
        lambda: ws.reorder(b, a),
        lambda: ws.close(a),
    ):
        change()
        records = ask()
        assert all(records is not earlier for earlier in seen)
        seen.append(records)
