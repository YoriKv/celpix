"""Folders in the Files list: where rows land, dragging into and out of them,
the folder gestures and their undo, and the list's other features beside them."""

from __future__ import annotations

from celpix.core.capabilities import ContentKind
from celpix.project import projectfile
from celpix.project.workspace import Folder, SortKey, new_slice
from celpix.ui.main_window import MainWindow


def _window(qtbot, tmp_path, *names, show: bool = False):
    """A window with one pixel file open per name, and the entries in order."""
    window = MainWindow()
    qtbot.addWidget(window)
    for name in names:
        path = tmp_path / f"{name}.4bpp.sfc"
        path.write_bytes(bytes((i * 7 + 3) & 0xFF for i in range(32 * 8)))
        window._load_pixel(str(path))
    if show:
        window.show()
    return window, list(window._workspace.entries)


def _shape(panel) -> list:
    """The tree as nested lists: a row is its name, a folder ``[name]``, and a
    row with children a ``(name, [children])`` pair."""
    from celpix.ui.entry_tree import row_of

    def visit(item):
        row = row_of(item)
        if row is None:
            name = item.text(0)
        elif isinstance(row, Folder):
            name = f"[{row.name}]"
        else:
            name = row.name.split(".")[0]
        kids = [visit(item.child(i)) for i in range(item.childCount())]
        return (name, kids) if kids else name

    tree = panel._tree
    return [visit(tree.topLevelItem(i)) for i in range(tree.topLevelItemCount())]


def _rename_in_place(qtbot, panel, name: str) -> None:
    """Type ``name`` into the inline editor that is open, and commit it."""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QLineEdit

    editor = panel._tree.findChildren(QLineEdit)[-1]
    editor.setText(name)
    QTest.keyClick(editor, Qt.Key.Key_Return)
    qtbot.waitUntil(lambda: panel._editing is None)


def test_rows_land_in_their_folders_when_added_and_when_a_project_opens(
    qtbot, tmp_path
):
    window, (a, b) = _window(qtbot, tmp_path, "a", "b")
    ws, panel = window._workspace, window._files_panel
    art = ws.add_folder("art", section=ContentKind.PIXELS)
    ws.add_folder("maps", section=ContentKind.TILEMAP)  # a heading of its own
    cuts = ws.add_folder("cuts", anchor=a)
    a.folder = art
    panel.reconcile()
    # A slice that arrives already filed lands in its folder's row.
    cut = new_slice(a.path, "cut", 0, 64)
    cut.folder = cuts
    ws.insert(cut, ws.entries.index(a) + 1)
    expected = [
        ("Pixels", [("[art]", [("a", [("[cuts]", ["cut"])])]), "b"]),
        ("Tilemaps", ["[maps]"]),
    ]
    assert _shape(panel) == expected

    path = tmp_path / "p.celpix"
    projectfile.save_project(ws, str(path), window._registry)
    again, _ = _window(qtbot, tmp_path)
    again.open_project(str(path))
    assert _shape(again._files_panel) == expected


def test_a_drop_lands_in_a_folder_or_between_rows_of_its_own_scope_only(
    qtbot, tmp_path, monkeypatch
):
    from PySide6.QtCore import QPointF, Qt
    from PySide6.QtGui import QDropEvent
    from PySide6.QtWidgets import QTreeWidget

    window, (a, b, c) = _window(qtbot, tmp_path, "a", "b", "c", show=True)
    ws, panel = window._workspace, window._files_panel
    tree = panel._tree
    art = ws.add_folder("art", section=ContentKind.PIXELS)
    a.folder = art
    cut = ws.add_slice(a.path, "cut", 64, 64)
    panel.reconcile()
    on = QTreeWidget.DropIndicatorPosition.OnItem
    above = QTreeWidget.DropIndicatorPosition.AboveItem
    below = QTreeWidget.DropIndicatorPosition.BelowItem

    def item(row):
        return (
            panel._folder_items[row] if isinstance(row, Folder) else panel._items[row]
        )

    def event_at(target):
        rect = tree.visualItemRect(
            item(target) if target else panel._sections[ContentKind.PIXELS]
        )
        return QDropEvent(
            QPointF(rect.center()),
            Qt.DropAction.MoveAction,
            tree.model().mimeData([]),
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )

    def target(dragged, onto, position):
        tree._dragged = [item(row) for row in dragged]
        monkeypatch.setattr(tree, "dropIndicatorPosition", lambda: position)
        try:
            return tree._drop_target(event_at(onto))
        finally:
            tree._dragged = []

    assert target([b], art, on) == ([b], art, None)
    assert target([b], a, above) == ([b], art, a)
    assert target([b], c, below) == ([b], None, None)
    assert target([b, c], art, below) == ([b, c], None, None)  # past the dragged c
    assert target([b], a, on) is None  # onto an entry: a re-pointing
    assert target([art], art, on) is None  # onto itself
    assert target([art], a, above) is None  # inside itself
    assert target([cut], b, above) is None  # another scope
    assert target([b], None, above) is None  # a heading

    # A selection spanning two scopes is not dragged at all.
    started = []
    monkeypatch.setattr(QTreeWidget, "startDrag", lambda *_: started.append(True))
    tree.setCurrentItem(panel._items[b])
    panel._items[cut].setSelected(True)
    tree.startDrag(Qt.DropAction.MoveAction)
    assert started == []

    # A real drop: the model moves, the row follows, one undo step takes it back.
    tree._dragged = [panel._items[b]]
    monkeypatch.setattr(tree, "dropIndicatorPosition", lambda: on)
    tree.dropEvent(event_at(art))
    tree._dragged = []
    assert ws.folder_layout_rows(window._registry).rows[art] == [a, b]
    assert panel._items[b].parent() is panel._folder_items[art]
    window._undo_stack.undo()
    assert (
        b.folder is None
        and panel._items[b].parent() is panel._sections[ContentKind.PIXELS]
    )


def test_group_rename_move_and_remove_each_undo_as_one_step(qtbot, tmp_path):
    from PySide6.QtCore import Qt

    window, (a, b, c) = _window(qtbot, tmp_path, "a", "b", "c", show=True)
    ws, panel = window._workspace, window._files_panel
    tree = panel._tree
    stack = window._undo_stack
    tree.setCurrentItem(panel._items[a])
    panel._items[b].setSelected(True)
    tree.setFocus()

    qtbot.keyClick(tree, Qt.Key.Key_G, Qt.KeyboardModifier.ControlModifier)
    _rename_in_place(qtbot, panel, "Sprites")
    assert _shape(panel) == [("Pixels", [("[Sprites]", ["a", "b"]), "c"])]
    assert [stack.text(i) for i in range(stack.count())][-2:] == [
        'group in "New Folder"',
        "rename folder",
    ]
    folder = ws.folders[0]

    window._move_rows_to_folder([c], folder)
    assert _shape(panel) == [("Pixels", [("[Sprites]", ["a", "b", "c"])])]
    stack.undo()
    stack.undo()
    assert _shape(panel) == [("Pixels", [("[New Folder]", ["a", "b"]), "c"])]
    stack.undo()
    assert _shape(panel) == [("Pixels", ["a", "b", "c"])]
    assert ws.folders == []
    stack.redo()
    stack.redo()
    assert _shape(panel) == [("Pixels", [("[Sprites]", ["a", "b"]), "c"])]

    entries = list(ws.entries)
    window._remove_folders([folder])
    # Up a level, where filing them in left them in the flat list: last.
    assert _shape(panel) == [("Pixels", ["c", "a", "b"])]
    assert ws.entries == entries  # a folder takes no entry with it
    stack.undo()
    assert _shape(panel) == [("Pixels", [("[Sprites]", ["a", "b"]), "c"])]


def test_delete_on_folders_alone_removes_them_and_keeps_their_rows(qtbot, tmp_path):
    from PySide6.QtCore import Qt

    window, (a, b) = _window(qtbot, tmp_path, "a", "b", show=True)
    ws, panel = window._workspace, window._files_panel
    folder = ws.add_folder("art", section=ContentKind.PIXELS)
    a.folder = folder
    panel.reconcile()
    panel._tree.setCurrentItem(panel._folder_items[folder])
    assert window._workspace.current is not None  # picking a folder opens nothing
    panel._tree.setFocus()

    qtbot.keyClick(panel._tree, Qt.Key.Key_Delete)
    assert ws.folders == [] and ws.entries == [a, b]
    assert _shape(panel) == [("Pixels", ["a", "b"])]


def test_a_row_in_a_section_folder_stays_put_when_it_is_redrawn(qtbot, tmp_path):
    window, (a, b) = _window(qtbot, tmp_path, "a", "b")
    ws, panel = window._workspace, window._files_panel
    folder = ws.add_folder("art", section=ContentKind.PIXELS)
    a.folder = folder
    panel.reconcile()
    item = panel._items[a]
    panel.refresh_entry(a)
    panel.set_registry(window._registry)
    assert panel._items[a] is item
    assert item.parent() is panel._folder_items[folder]


def test_moves_and_sorts_stay_among_the_entries_of_one_folder(qtbot, tmp_path):
    window, (a, b, c) = _window(qtbot, tmp_path, "a", "b", "c")
    ws, panel = window._workspace, window._files_panel
    folder = ws.add_folder("art", section=ContentKind.PIXELS)
    ws.move_rows([a, b], folder, None)
    panel.reconcile()

    # The first entry under the folder rows has nowhere above it to go.
    assert panel.move_target(c, -1) == (False, None)
    assert panel.sibling_entries(c) == [c]

    window._move_entries([b], -1)
    assert _shape(panel) == [("Pixels", [("[art]", ["b", "a"]), "c"])]
    window._sort_entries(b, SortKey.NAME)
    assert _shape(panel) == [("Pixels", [("[art]", ["a", "b"]), "c"])]
    window._undo_stack.undo()
    assert _shape(panel) == [("Pixels", [("[art]", ["b", "a"]), "c"])]


def test_the_filter_shows_a_folder_only_for_what_it_holds(qtbot, tmp_path):
    window, (a, b) = _window(qtbot, tmp_path, "a", "b")
    ws, panel = window._workspace, window._files_panel
    folder = ws.add_folder("art", section=ContentKind.PIXELS)
    a.folder = folder
    panel.reconcile()
    row = panel._folder_items[folder]
    row.setExpanded(False)

    panel._filter.setText("art")  # its own name is not a match
    assert row.isHidden()
    panel._filter.setText("a.4bpp")
    assert not row.isHidden() and row.isExpanded()
    assert panel._items[b].isHidden()
    panel._filter.setText("")
    assert not row.isHidden() and not row.isExpanded()  # put back as it was


def test_pasting_beside_a_filed_row_files_the_copy_with_it(qtbot, tmp_path):
    window, (a,) = _window(qtbot, tmp_path, "a")
    ws = window._workspace
    cut = ws.add_slice(a.path, "cut", 64, 64)
    folder = ws.add_folder("cuts", anchor=a)
    ws.move_rows([cut], folder, None)
    window._files_panel.reconcile()

    window._duplicate_entry(cut)
    copy = ws.entries[-1]
    assert copy is not cut and ws.folder_of(copy) is folder
    window._copy_entry(cut)
    window._paste_entries(a)  # aimed at the file row: lands under it, unfiled
    assert ws.folder_of(ws.entries[-1]) is None


def test_no_row_reserves_an_icon_box_and_each_level_steps_in_by_the_indent(
    qtbot, tmp_path
):
    from PySide6.QtWidgets import QStyle, QStyleOptionViewItem

    from celpix.ui.file_list_panel import INDENT

    window, (a,) = _window(qtbot, tmp_path, "a", show=True)
    ws, panel = window._workspace, window._files_panel
    tree = panel._tree
    folder = ws.add_folder("art", section=ContentKind.PIXELS)
    cut = ws.add_slice(a.path, "cut", 64, 64)
    panel.reconcile()

    def text_x(item) -> int:
        index = tree.indexFromItem(item)
        option = QStyleOptionViewItem()
        tree.initViewItemOption(option)
        option.rect = tree.visualRect(index)
        tree.itemDelegate().initStyleOption(option, index)
        rect = tree.style().subElementRect(
            QStyle.SubElement.SE_ItemViewItemText, option, tree
        )
        return rect.x() - option.rect.x()

    header = panel._sections[ContentKind.PIXELS]
    rows = (header, panel._items[a], panel._items[cut], panel._folder_items[folder])
    levels = [tree.visualItemRect(item).x() for item in rows]
    # Text flush with the row where there is no icon (heading, pixel file), and
    # past one icon box where there is (slice, folder); one indent per level.
    assert ([text_x(item) > 0 for item in rows], levels[1] - levels[0]) == (
        [False, False, True, True],
        INDENT,
    )


def test_alt_arrows_step_folders_among_their_siblings_as_one_undo_step(qtbot, tmp_path):
    from PySide6.QtCore import Qt

    window, (a, b, c) = _window(qtbot, tmp_path, "a", "b", "c", show=True)
    ws, panel = window._workspace, window._files_panel
    tree, stack = panel._tree, window._undo_stack
    x = ws.add_folder("x", section=ContentKind.PIXELS)
    ws.add_folder("y", section=ContentKind.PIXELS)
    z = ws.add_folder("z", section=ContentKind.PIXELS)
    panel.reconcile()
    tree.setCurrentItem(panel._folder_items[z])
    tree.setFocus()

    def alt(key) -> None:
        qtbot.keyClick(tree, key, Qt.KeyboardModifier.AltModifier)

    # Twice in a row: the folder stays selected, and then pins at the head.
    alt(Qt.Key.Key_Up)
    alt(Qt.Key.Key_Up)
    depth = stack.count()
    alt(Qt.Key.Key_Up)
    assert _shape(panel) == [("Pixels", ["[z]", "[x]", "[y]", "a", "b", "c"])]
    assert stack.count() == depth and stack.text(depth - 1) == 'move folder "z"'
    assert panel.selected_folders() == [z]
    stack.undo()
    assert _shape(panel) == [("Pixels", ["[x]", "[z]", "[y]", "a", "b", "c"])]
    stack.redo()

    # A folder and an entry: each steps within its own block, one undo step.
    panel._items[c].setSelected(True)
    alt(Qt.Key.Key_Down)
    assert _shape(panel) == [("Pixels", ["[x]", "[z]", "[y]", "a", "b", "c"])]
    # c is pinned at the end, so only the folder half moves: no macro.
    assert stack.count() == depth + 1 and stack.text(depth) == 'move folder "z"'
    tree.setCurrentItem(panel._folder_items[x])
    panel._items[b].setSelected(True)
    alt(Qt.Key.Key_Down)
    assert _shape(panel) == [("Pixels", ["[z]", "[x]", "[y]", "a", "c", "b"])]
    assert stack.count() == depth + 2 and stack.text(depth + 1) == "move 2 rows"
    stack.undo()
    assert _shape(panel) == [("Pixels", ["[x]", "[z]", "[y]", "a", "b", "c"])]


def test_a_cleared_filter_shows_empty_folders_again(qtbot, tmp_path):
    window, (a, b) = _window(qtbot, tmp_path, "a", "b")
    ws, panel = window._workspace, window._files_panel
    empty = ws.add_folder("empty", section=ContentKind.PIXELS)
    panel.reconcile()
    row = panel._folder_items[empty]
    panel._filter.setText("a.4bpp")
    assert row.isHidden()
    panel._filter.setText("")
    assert not row.isHidden()
    # So a row filed into it afterwards is on screen with it.
    window._move_rows_to_folder([b], empty)
    assert not row.isHidden() and not panel._items[b].isHidden()


def test_an_undone_remove_folder_brings_its_row_back_open(qtbot, tmp_path):
    window, (a, b) = _window(qtbot, tmp_path, "a", "b")
    ws, panel = window._workspace, window._files_panel
    folder = ws.add_folder("art", section=ContentKind.PIXELS)
    a.folder = folder
    panel.reconcile()
    window._remove_folders([folder])
    window._undo_stack.undo()
    assert panel._folder_items[folder].isExpanded()


def test_a_folder_step_under_a_filter_keeps_the_rows_that_were_picked(qtbot, tmp_path):
    window, (a, b, c) = _window(qtbot, tmp_path, "a", "b", "c")
    ws, panel = window._workspace, window._files_panel
    folder = ws.add_folder("art", section=ContentKind.PIXELS)
    panel.reconcile()
    panel._filter.setText("sfc")
    panel._tree.clearSelection()
    for entry in (a, b):
        panel._items[entry].setSelected(True)
    window._move_rows_to_folder(panel.selected_rows(), folder)
    assert panel.selected_rows() == [a, b]


def test_previous_and_next_entry_step_past_folder_rows(qtbot, tmp_path):
    window, (a, b, c) = _window(qtbot, tmp_path, "a", "b", "c", show=True)
    ws, panel = window._workspace, window._files_panel
    folder = ws.add_folder("art", section=ContentKind.PIXELS)
    ws.move_rows([b], folder, None)
    ws.add_folder("empty", section=ContentKind.PIXELS)  # between b and a
    panel.reconcile()
    window._activate_entry(a)

    panel.step_row(-1)  # a -> past the empty folder's row -> b
    assert ws.current is b and panel._tree.currentItem() is panel._items[b]
    panel.step_row(-1)  # only the folder row above: stays put
    assert ws.current is b and panel._tree.currentItem() is panel._items[b]


def test_move_to_folder_offers_the_rows_own_folder_dead(qtbot, tmp_path, opened_menus):
    from PySide6.QtWidgets import QMenu

    window, (a, b) = _window(qtbot, tmp_path, "a", "b", show=True)
    ws, panel = window._workspace, window._files_panel
    here = ws.add_folder("here", section=ContentKind.PIXELS)
    there = ws.add_folder("there", section=ContentKind.PIXELS)
    a.folder = here
    panel.reconcile()
    panel._tree.setCurrentItem(panel._items[a])
    panel._show_menu(panel._tree.visualItemRect(panel._items[a]).center())
    sub = next(
        m for m in opened_menus[-1].findChildren(QMenu) if "Move to Folder" in m.title()
    )
    live = {act.text(): act.isEnabled() for act in sub.actions() if act.text()}
    assert live == {"here": False, "there": True, "&Out of Folder": True}
    assert there in ws.folders
