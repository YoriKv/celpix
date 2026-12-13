"""The Files dock's tree: selection, row keys and drag-and-drop.

The widget half of :class:`~celpix.ui.file_list_panel.FileListPanel` — what the
list does with the keyboard and the mouse before the panel decides what any of
it *means*. It knows rows and reports entries and folders; it never reads the
workspace.
"""

from __future__ import annotations

from PySide6.QtCore import QMimeData, Qt, Signal
from PySide6.QtGui import QKeySequence
from PySide6.QtWidgets import QAbstractItemView, QTreeWidget, QTreeWidgetItem, QWidget

from celpix.ui.widgets import ShortcutIsland

__all__ = [
    "DUPLICATE_KEY",
    "FOLDER_ROLE",
    "GROUP_KEY",
    "EntryTree",
    "row_of",
    "scope_root",
]

# Where a folder row keeps its :class:`~celpix.project.folders.Folder`. Not the
# entry role: every handler that reads an entry off a row skips a row whose entry
# is None — a section heading — and a folder row has to be skipped by all of them
# in the same way, so its entry role stays None and the folder lives beside it.
FOLDER_ROLE = Qt.ItemDataRole.UserRole + 1

# Gather the selected rows into a new folder. Bound nowhere else in the window,
# so like Duplicate it arrives here as an ordinary press.
GROUP_KEY = QKeySequence("Ctrl+G")

# Duplicate a row. Not a QKeySequence.StandardKey: Qt has no standard for it, and
# Ctrl+D is what every list-of-things editor spells it as. Named here because the
# tree matches the key and the context menu labels it, and the two must agree.
DUPLICATE_KEY = QKeySequence("Ctrl+D")


def row_of(item: QTreeWidgetItem | None) -> object | None:
    """The entry or folder ``item`` shows; None for a section heading."""
    if item is None:
        return None
    entry = item.data(0, Qt.ItemDataRole.UserRole)
    return entry if entry is not None else item.data(0, FOLDER_ROLE)


def _is_folder(item: QTreeWidgetItem) -> bool:
    return item.data(0, FOLDER_ROLE) is not None


def _walk(item: QTreeWidgetItem) -> list[QTreeWidgetItem]:
    """Every row under ``item``, in the order the list shows them."""
    found: list[QTreeWidgetItem] = []
    for i in range(item.childCount()):
        child = item.child(i)
        found.append(child)
        found += _walk(child)
    return found


def scope_root(item: QTreeWidgetItem) -> QTreeWidgetItem | None:
    """The row ``item``'s scope hangs from: the section heading or the entry row
    above it, past any folder rows between. None above a heading."""
    parent = item.parent()
    while parent is not None and _is_folder(parent):
        parent = parent.parent()
    return parent


class EntryTree(ShortcutIsland, QTreeWidget):
    """A tree that records when a selection change is driven by the keyboard,
    and owns the Delete key while it has focus.

    Selecting a row loads it into the view, which normally hands focus to the
    canvas so arrow keys drive the pixels. But while the user is *browsing* the
    list with the arrow keys, stealing focus mid-scroll would break the very
    keys they are navigating with. The flag is true only for the duration of a
    key-driven selection change (it wraps the base handler that emits
    ``currentItemChanged``), so the panel can tell an arrow-key move apart from a
    click and keep focus on the list for the former.

    While it has focus it is a :class:`~celpix.ui.widgets.ShortcutIsland`, so the
    canvas editing shortcuts don't act on the canvas selection from here. That is
    also what disambiguates Delete, which the list binds too: left to compete with
    the canvas's Clear, Qt sees two claims on the key and fires neither, so it
    silently does nothing. Delete removes the entry and Cut/Copy/Paste act on the
    rows rather than on the tiles behind them; the arrow keys reach the tree's own
    navigation through the app-wide filter that already yields to this widget.

    Duplicate and Group in New Folder are the keys here that are *not* claimed
    from anywhere — Ctrl+D and Ctrl+G are bound nowhere else in the window, so
    they arrive as ordinary presses and only have to be recognised before the
    base class sees them.

    Selection is **extended**: Shift for a range, Ctrl for one more row, and
    Shift+arrows for a range from the keyboard — which is what those keys mean in
    every list, and so is what they mean here. Reordering rows has no such
    convention to borrow, and takes **Alt+Up/Down**. That reaches this widget for
    the same reason Alt+Left/Right reach the window's Back and Forward: the
    app-wide navigation filter declines anything carrying Alt
    (``NavigationMixin._handle_nav_key``), so the key arrives here as an ordinary
    press.
    """

    delete_pressed = Signal()  # Delete with the list focused - remove the entries
    move_pressed = Signal(int)  # Alt+Up/Down - reorder by -1 / +1
    cut_pressed = Signal()
    copy_pressed = Signal()
    paste_pressed = Signal()
    duplicate_pressed = Signal()  # Ctrl+D
    group_pressed = Signal()  # Ctrl+G
    # A finished internal drag: the dragged rows (entries and folders), the folder
    # they land in (None for the root of their scope), and the row they land in
    # front of (None for last).
    rows_dropped = Signal(object, object, object)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.key_navigating = False
        # Shift for a range, Ctrl for one more row - what a user reaches for to
        # remove or move a handful of entries in one gesture. What a multi-row
        # selection then *means* is the panel's question, not the tree's.
        self.setSelectionMode(QTreeWidget.SelectionMode.ExtendedSelection)
        # Rows are dragged to rearrange them — reordered, or filed into a folder —
        # and nothing else, so the drag never leaves the widget and never carries
        # a payload of its own: the drop handler below reads the dragged rows off
        # the tree and reports a destination for the *model* to move them to,
        # rather than letting the view move items the workspace still believes
        # are somewhere else.
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.setDropIndicatorShown(True)
        self.setDragDropMode(QTreeWidget.DragDropMode.InternalMove)
        self._dragged: list[QTreeWidgetItem] = []

    def keyPressEvent(self, event) -> None:
        if event.matches(QKeySequence.StandardKey.Delete):
            self.delete_pressed.emit()
            event.accept()
            return
        for sequence, signal in (
            (QKeySequence.StandardKey.Cut, self.cut_pressed),
            (QKeySequence.StandardKey.Copy, self.copy_pressed),
            (QKeySequence.StandardKey.Paste, self.paste_pressed),
        ):
            if event.matches(sequence):
                signal.emit()
                event.accept()
                return
        # Compared as a sequence, not with ``matches``, which only speaks
        # StandardKey — and Qt has no standard key for Duplicate.
        pressed = QKeySequence(event.keyCombination())
        for key, signal in (
            (DUPLICATE_KEY, self.duplicate_pressed),
            (GROUP_KEY, self.group_pressed),
        ):
            if pressed == key:
                signal.emit()
                event.accept()
                return
        if event.modifiers() == Qt.KeyboardModifier.AltModifier and event.key() in (
            Qt.Key.Key_Up,
            Qt.Key.Key_Down,
        ):
            self.move_pressed.emit(-1 if event.key() == Qt.Key.Key_Up else 1)
            event.accept()
            return
        self.key_navigating = True
        try:
            super().keyPressEvent(event)  # emits currentItemChanged synchronously
        finally:
            self.key_navigating = False

    def step_row(self, delta: int) -> None:
        """Move to the row above (``delta < 0``) or below, exactly as Up/Down do
        with the list focused — the same cursor walk, so a collapsed group, a row
        the filter hid and the Palettes header are passed over the same way.

        Flagged as a keyboard move for the reason a real arrow press is: the
        activation it causes leaves focus wherever the user is, rather than
        handing it to the canvas between one step and the next.

        Unlike an arrow it lands on **entry rows only**: Previous / Next *Entry*
        is a walk through documents, and a folder row opens none, so it is
        stepped past. With no entry row further on, the highlight stays put.
        """
        action = (
            QAbstractItemView.CursorAction.MoveDown
            if delta > 0
            else QAbstractItemView.CursorAction.MoveUp
        )
        index = self.moveCursor(action, Qt.KeyboardModifier.NoModifier)
        onward = self.indexBelow if delta > 0 else self.indexAbove
        while index.isValid() and index.data(Qt.ItemDataRole.UserRole) is None:
            index = onward(index)  # past folder rows, as the cursor walk goes
        if not index.isValid() or index == self.currentIndex():
            return
        self.key_navigating = True
        try:
            self.setCurrentIndex(index)  # clears and selects, as the arrow does
        finally:
            self.key_navigating = False
        self.scrollTo(index)

    # -- rearranging by drag ------------------------------------------------
    def startDrag(self, actions) -> None:  # noqa: ANN001, N802 — Qt override
        # Which rows are being dragged is read here rather than off the drop's
        # mime data: the drag never leaves this widget, so the items themselves
        # are the honest handle, and Qt's default encoding would only give them
        # back as row numbers in a tree that is about to change shape.
        #
        # Every picked row travels, provided they all share one scope — the same
        # section heading or the same file's children. A set spanning two scopes
        # has no single place it could land, so the drag is refused outright
        # rather than moving the row under the cursor and leaving the rest.
        picked = [
            item
            for item in self.selectedItems()
            if not item.isHidden() and row_of(item) is not None
        ]
        roots = {id(scope_root(item)) for item in picked}
        if not picked or len(roots) != 1:
            return
        root = scope_root(picked[0])
        if root is None:
            return
        # In on-screen order, for a signal that reads the way the list does.
        chosen = {id(item) for item in picked}
        self._dragged = [item for item in _walk(root) if id(item) in chosen]
        # Qt accepts a drop *between* two rows only when their **parent** is a
        # drop target, and a drop *on* a row only when the row is — so the scope
        # being rearranged, and every folder in it, is opened for the length of
        # the drag and closed again after. Without this a drag over a sibling
        # shows the "no drop" cursor and no indicator line. It is opened only for
        # the drag because the rest of the time nothing here is a drop target at
        # all; which of the places it offers are legal is ``_drop_target``'s
        # call alone.
        opened = [root, *self._folders_under(root)]
        for item in opened:
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsDropEnabled)
        try:
            super().startDrag(actions)
        finally:
            for item in opened:
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsDropEnabled)
            self._dragged = []

    def mimeData(self, items) -> QMimeData:  # noqa: ANN001, N802 — Qt override
        # The drag's payload, which is deliberately nothing: the model's own
        # format named and left empty. Qt's default writes every role of every
        # dragged row into it, and a row's role holds its Entry — so the default
        # pickles the entry, document and all: the whole file's bytes for a file
        # row, and for a document that holds a closure (a tilemap's guarded cell
        # methods) a pickling error raised inside Qt, which takes the app down.
        # The format has to be there all the same, or the base class refuses the
        # drag as one it has no way to read.
        mime = QMimeData()
        for name in self.mimeTypes():
            mime.setData(name, b"")
        return mime

    @staticmethod
    def _folders_under(root: QTreeWidgetItem) -> list[QTreeWidgetItem]:
        """The folder rows of ``root``'s scope, nested ones included."""
        found: list[QTreeWidgetItem] = []
        pending = [root.child(i) for i in range(root.childCount())]
        while pending:
            item = pending.pop()
            if _is_folder(item):
                found.append(item)
                pending += [item.child(i) for i in range(item.childCount())]
        return found

    def _drop_target(
        self,
        event,  # noqa: ANN001 — QDragMoveEvent / QDropEvent
    ) -> tuple[list[object], object | None, object | None] | None:
        """The dragged rows, the folder they would land in (None for the root of
        their scope) and the row they would land in front of (None for last) —
        or None when this drop is refused.

        A drop **on** a row files the rows into it, so it is accepted only on a
        folder; on any other row it would be a re-pointing — a slice reading a
        different file's offsets — which is a decision for a dialog, not for
        aiming. A drop **between** rows lands in whatever holds those rows. Either
        way the place has to be in the dragged rows' own scope, and never on or
        inside a row being dragged.
        """
        dragged = self._dragged
        if not dragged:
            return None
        target = self.itemAt(event.position().toPoint())
        if target is None or row_of(target) is None:
            return None  # empty space, or a section heading
        root = scope_root(dragged[0])
        node: QTreeWidgetItem | None = target
        while node is not None:
            if any(node is item for item in dragged):
                return None  # on a dragged row, or inside a dragged folder
            node = node.parent()
        position = self.dropIndicatorPosition()
        if position is QTreeWidget.DropIndicatorPosition.OnItem:
            if not _is_folder(target) or scope_root(target) is not root:
                return None
            return self._rows(), target.data(0, FOLDER_ROLE), None
        container = target.parent()
        if container is None:
            return None
        if container is not root and not (
            _is_folder(container) and scope_root(container) is root
        ):
            return None
        if position is QTreeWidget.DropIndicatorPosition.AboveItem:
            before: QTreeWidgetItem | None = target
        elif position is QTreeWidget.DropIndicatorPosition.BelowItem:
            # The next row that is staying put: a dragged row cannot be what the
            # others land in front of, since it is leaving that place itself.
            at = container.indexOfChild(target) + 1
            before = None
            while at < container.childCount():
                after = container.child(at)
                if not any(after is item for item in dragged):
                    before = after
                    break
                at += 1
        else:
            return None
        folder = container.data(0, FOLDER_ROLE) if _is_folder(container) else None
        return self._rows(), folder, row_of(before)

    def _rows(self) -> list[object]:
        return [row_of(item) for item in self._dragged]

    def dragMoveEvent(self, event) -> None:  # noqa: ANN001, N802 — Qt override
        # The base class decides where the indicator is drawn, so it runs first;
        # what it accepted is then overruled for anything the rules above refuse,
        # which is what makes an illegal target show the "no drop" cursor rather
        # than accepting and quietly doing nothing.
        super().dragMoveEvent(event)
        if self._drop_target(event) is None:
            event.ignore()

    def dropEvent(self, event) -> None:  # noqa: ANN001, N802 — Qt override
        landing = self._drop_target(event)
        if landing is None:
            event.ignore()
            return
        # Accepted, but as **IgnoreAction** and without the base class: Qt's own
        # internal move would take the rows out and put them back on its own,
        # leaving the view holding an arrangement the workspace never agreed to
        # (and no undo step for it). The signal is the whole of what a drop does;
        # the rows move when the model has.
        event.setDropAction(Qt.DropAction.IgnoreAction)
        event.accept()
        self.rows_dropped.emit(*landing)
