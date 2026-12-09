"""The composite dialog: which entries a view is assembled from, and in what order.

One dialog serves both creating a composite view (New Composite View) and
editing an existing one's pieces — the caller sets the ``title`` and prefills
the list.

The list **is** the entry (``docs/design/composite-entry.md``): an order and a
running length, and nothing else. No formats — a composite carries no container,
reshape or compression of its own because every piece carries its own, and the
*pixel* format is set on the view bar like any other entry's, since a tile window
is read at whatever depth its consumer wants rather than its sources'.

The one reading asked here is the coarsest: **Pixel or Palette** — a tile window,
or a colour table read through the palette-swatch codec and filed with the
palettes. It is what decides where the row lands and what the second position
column counts, so it belongs beside the name rather than behind the view bar's
full format list; the depth, or the colour format, is still the bar's.

**Runs are measured in bytes**, and the two position columns say the same place
twice on purpose. *At* is the byte the run starts on, which is what a VRAM upload
table is written in and what a piece's own range addresses; the second is that
same place in the index space the entry's own format reads — *Tile* for a tile
window, which is what a cell means, and *Color* where the entry is read through
the palette-swatch codec, which is what a colour table's rows mean
(``docs/design/palette-editing.md``). Both are derived from the list above them,
so a move or a removal re-answers every row.

**A blank row is the only editable length.** A source row's is its entry's own
size, or a range a project stated; neither is this dialog's to invent. It reads
no bytes itself: a source added here is sized by the caller's ``measure``, which
assembles it the way the view will. A hole has no entry to speak for it — the
tile windows this exists to reproduce have gaps (a console loads one span, skips
the next), and that length is what keeps every piece after it on the index the
maps expect. A blank row states it one of two ways: **Blank**, a length, or
**Blank up to**, the byte position of the view the run ends at — the upload
table's next address, which holds the run after it there whatever the runs above
turn out to hold. The second's length is derived from the rows above it, so it
is shown rather than edited, and a row already past its position says so.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtGui import QBrush
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QSpinBox,
    QStyle,
    QStyleOptionComboBox,
    QStylePainter,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from celpix.core.address import format_hex
from celpix.project.workspace import CompositePiece, Entry, can_compose
from celpix.ui.searchable_combo import SearchableComboBox
from celpix.ui.theme import WARNING_INK
from celpix.ui.widgets import (
    ErrorLabel,
    add_labelled,
    counted,
    dialog_buttons,
    hex_spin,
    run_modal,
    select_only,
)

__all__ = ["CompositeDialog", "CompositeParams"]

# What a blank run may be dialled to, in bytes. The ceiling is a whole console
# tile window several times over — a composite view is an index space, and every
# index space in hand is far smaller — so it is a guard against a typo costing
# gigabytes rather than a claim about what is reasonable.
MAX_PAD_BYTES = 0x100000

# The Add source picker's closed width. Its popup widens back to the longest
# entry name, so this only has to fit the placeholder beside the other buttons.
SOURCE_PICKER_WIDTH = 140


class _ActionPicker(SearchableComboBox):
    """A searchable picker that is an action, and so rests on its placeholder.

    QComboBox paints its placeholder in the palette's *PlaceholderText* role —
    the grey of a hint, which on a button-shaped control reads as disabled. Here
    the placeholder is the control's label rather than a hint about an empty
    value, so it is painted the way ``QComboBox.paintEvent`` paints a chosen
    row: in the ordinary button ink, and greyed only when the picker really is.
    """

    def paintEvent(self, event) -> None:  # noqa: ARG002, ANN001 — Qt override
        painter = QStylePainter(self)
        option = QStyleOptionComboBox()
        self.initStyleOption(option)
        painter.drawComplexControl(QStyle.ComplexControl.CC_ComboBox, option)
        if self.currentIndex() < 0:
            option.currentText = self.placeholderText()
        painter.drawControl(QStyle.ControlElement.CE_ComboBoxLabel, option)


class _BlankCell(QWidget):
    """A blank row's Source cell: which way the run is sized, and its position.

    **Blank** is a fixed length, edited in the row's length column; **Blank up
    to** runs to a byte position of the view, which ``target`` holds and which
    only shows in that mode.
    """

    def __init__(self, piece: CompositePiece, step: int) -> None:
        super().__init__()
        self.mode = QComboBox()
        self.mode.addItem("Blank", False)
        self.mode.addItem("Blank up to", True)
        self.mode.setToolTip(
            "• Blank - a run of a fixed length\n"
            "• Blank up to - a run that ends at a byte position,\n"
            "  so the run after it starts there"
        )
        self.target = hex_spin(
            1,
            MAX_PAD_BYTES,
            "Byte position in the view this run ends at\n"
            "The run after it starts there,\n"
            "whatever the runs above it hold",
            max(1, piece.until),
        )
        self.target.setSingleStep(step)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.mode)
        row.addWidget(self.target)
        row.addStretch(1)
        self.mode.setCurrentIndex(1 if piece.pads_until else 0)
        self.target.setVisible(piece.pads_until)

    def up_to(self) -> bool:
        """Whether the run is sized by a position rather than a length."""
        return bool(self.mode.currentData())


class CompositeParams:
    """What the dialog returns: a name, an ordered list of pieces, and whether the
    view reads as a colour table.

    Mutable, unlike :class:`~celpix.project.workspace.SliceParams`, because of
    ``pixel_preset_id``, which is not the dialog's: it is the exact format the
    window resolved ``palette`` to, set on the result on the way to the undo
    stack so an undo puts back the depth the user had rather than a fresh guess
    at one. Empty means "leave the format alone". Equality leaves it out for the
    same reason — two answers the user gave the same way are the same answer,
    whichever format the window then resolved them to.
    """

    def __init__(
        self,
        name: str,
        pieces: tuple[CompositePiece, ...],
        palette: bool = False,
        pixel_preset_id: str = "",
    ) -> None:
        self.name = name
        self.pieces = pieces
        self.palette = palette
        self.pixel_preset_id = pixel_preset_id

    def __eq__(self, other: object) -> bool:
        return (
            isinstance(other, CompositeParams)
            and other.name == self.name
            and other.pieces == self.pieces
            and other.palette == self.palette
        )


class CompositeDialog(QDialog):
    def __init__(
        self,
        *,
        entry: Entry,
        candidates: list[Entry],
        measure_unit: Callable[[bool], tuple[int, str]],
        measure: Callable[[CompositePiece], CompositePiece],
        name: str = "",
        pieces: tuple[CompositePiece, ...] = (),
        palette: bool = False,
        title: str = "New Composite View",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self._entry = entry
        # Filtered by the same rule the assembly applies, so what is offered and
        # what is accepted cannot disagree (``can_compose``): no composites, no
        # maps, no palettes, and never this entry itself.
        self._candidates = [e for e in candidates if can_compose(entry, e)]
        # Who answers the unit's size in bytes and its name, for the reading the
        # dialog opens on and again whenever Pixel / Palette flips: the window's
        # question, since only it knows which format each would pick. A unit is a
        # tile for a tile window and a colour word for a colour table.
        self._measure_unit = measure_unit
        unit_bytes, unit_label = measure_unit(palette)
        self._unit_bytes = max(1, unit_bytes)
        # Kept for the total under the list, which counts the same unit the second
        # position column does.
        self._unit_label = unit_label
        # Sizes a source on its way into the list (:meth:`_on_source_picked`).
        self._measure = measure
        self._params: CompositeParams | None = None

        self._name = QLineEdit(name)
        self._name.setToolTip("Name in the Files list")
        self._reading = QComboBox()
        self._reading.addItem("Pixel", False)
        self._reading.addItem("Palette", True)
        self._reading.setCurrentIndex(1 if palette else 0)
        self._reading.setToolTip(
            "• Pixel - a tile window, read in a pixel format\n"
            "• Palette - a color table, listed with the palettes"
        )

        self._list = QTreeWidget()
        # The second position column is named for what the entry's own format
        # reads a unit as, because that is what the user is transcribing against:
        # tiles for a tile window, colours for one read through the palette-swatch
        # codec (``docs/design/palette-editing.md``).
        self._list.setHeaderLabels(["At", unit_label, "Source", "Bytes"])
        self._list.setRootIsDecorated(False)
        self._list.setUniformRowHeights(True)
        self._list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._list.setToolTip(
            "Runs the view is assembled from, in order\n"
            "Byte N of the view is byte N of the run covering it"
        )
        header = self._list.header()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)

        self._total = QLabel()
        self._error = ErrorLabel()
        # The only check OK makes is on the name, so an edit there answers it.
        self._name.textChanged.connect(self._error.dismiss)

        self._add_source = self._source_picker()
        self._add_blank = QPushButton("Add blank")
        self._add_blank.setToolTip(
            "Append a run of blank bytes, for a hole in the window\n"
            "Blank bytes cannot be painted on"
        )
        self._add_blank.clicked.connect(
            lambda: self._append(CompositePiece(length=self._unit_bytes))
        )
        self._up = QPushButton("Move up")
        self._up.clicked.connect(lambda: self._move(-1))
        self._down = QPushButton("Move down")
        self._down.clicked.connect(lambda: self._move(1))
        self._remove = QPushButton("Remove")
        self._remove.clicked.connect(self._remove_selected)

        layout = QVBoxLayout(self)
        naming = QHBoxLayout()
        add_labelled(naming, "Name:", self._name, self._name.toolTip())
        naming.addWidget(self._reading)
        layout.addLayout(naming)
        layout.addWidget(self._list)
        layout.addWidget(self._total)
        buttons_row = QHBoxLayout()
        for button in (
            self._add_source,
            self._add_blank,
            self._up,
            self._down,
            self._remove,
        ):
            buttons_row.addWidget(button)
        buttons_row.addStretch(1)
        layout.addLayout(buttons_row)
        layout.addWidget(self._error)
        dialog_buttons(self, layout, self._validate_and_accept)

        for piece in pieces:
            self._append(piece)
        self._list.currentItemChanged.connect(lambda *_: self._sync_buttons())
        self._reading.currentIndexChanged.connect(self._on_reading_changed)
        self._sync_buttons()

    # -- building the list -------------------------------------------------
    def _source_picker(self) -> _ActionPicker:
        """The Add source picker: every entry this composite may read, in list order.

        A searchable dropdown rather than a menu, because a mapped ROM has
        hundreds of entries and a menu of them runs the height of the screen with
        no way to type a name. It is an *action*, not a setting, so it never
        holds a selection: it rests on its placeholder, and picking a row appends
        that entry and drops straight back to it — which is also what lets the
        same entry be added twice in a row.

        Disabled-looking-but-present is not offered — an entry that cannot supply
        bytes is simply absent, because the reason it cannot (it is a map, a
        palette, another composite) is a property of that entry rather than
        something the user can fix from here.
        """
        picker = _ActionPicker(SOURCE_PICKER_WIDTH)
        picker.setPlaceholderText("Add source…")
        for candidate in self._candidates:
            picker.addItem(candidate.name)
        picker.setCurrentIndex(-1)
        if not self._candidates:
            picker.setEnabled(False)
            picker.setToolTip("No other pixel entries are open")
            return picker
        picker.setToolTip(
            "Append a run holding the whole of another open entry\n"
            "A byte range of the entry can be set in the project file"
        )
        picker.activated.connect(self._on_source_picked)
        return picker

    def _on_source_picked(self, row: int) -> None:
        # The picker's rows are the candidates one for one — no headings — so
        # the row is the index.
        self._add_source.setCurrentIndex(-1)
        if 0 <= row < len(self._candidates):
            piece = CompositePiece(self._candidates[row])
            # Measured on the way in, so the row and the total state the run's
            # real size rather than the 0 an unassembled piece carries — the
            # position column is only worth reading if it is already true.
            self._append(self._measure(piece))

    def _append(self, piece: CompositePiece) -> None:
        item = QTreeWidgetItem(self._list)
        item.setData(0, Qt.ItemDataRole.UserRole, piece.entry)
        item.setData(1, Qt.ItemDataRole.UserRole, piece)
        if piece.is_pad:
            cell = _BlankCell(piece, self._unit_bytes)
            cell.mode.currentIndexChanged.connect(
                lambda *_: self._on_blank_mode_changed(item)
            )
            cell.target.valueChanged.connect(self._refresh)
            self._list.setItemWidget(item, 2, cell)
            if not piece.pads_until:
                self._list.setItemWidget(item, 3, self._length_spin(piece.extent))
        else:
            name = piece.entry.name if piece.entry is not None else "(missing)"
            # A range says so in the Source column, because the row is otherwise
            # indistinguishable from the whole entry and the difference is the
            # whole reason the run is where it is.
            if piece.is_ranged:
                last = piece.offset + piece.extent
                name += f"  [{format_hex(piece.offset)}\u2013{format_hex(last)}]"
            item.setText(2, name)
        select_only(self._list, item)
        self._refresh()

    def _length_spin(self, length: int) -> QSpinBox:
        """The length column's spin for a fixed blank run."""
        spin = QSpinBox()
        spin.setRange(1, MAX_PAD_BYTES)
        spin.setSingleStep(self._unit_bytes)  # one unit a click
        spin.setValue(max(1, length))
        spin.setToolTip("Length of the blank run in bytes")
        spin.valueChanged.connect(self._refresh)
        return spin

    def _on_blank_mode_changed(self, item: QTreeWidgetItem) -> None:
        """Switch a blank row between a length and a position, moving nothing.

        Each direction carries over what the row already produces: to **Blank up
        to**, the position the run ends at now; to **Blank**, the length it comes
        to now (at least 1, the least a fixed run may be).
        """
        cell = self._list.itemWidget(item, 2)
        at = self._start_of(item)
        if cell.up_to():
            spin = self._list.itemWidget(item, 3)
            cell.target.blockSignals(True)
            cell.target.setValue(at + spin.value())
            cell.target.blockSignals(False)
            self._list.removeItemWidget(item, 3)
        else:
            length = max(0, cell.target.value() - at)
            self._list.setItemWidget(item, 3, self._length_spin(length))
        cell.target.setVisible(cell.up_to())
        self._refresh()

    def _start_of(self, item: QTreeWidgetItem) -> int:
        """The byte ``item``'s run starts at — read from the rows above it only."""
        return self._layout(stop=item)[-1][1]

    def _layout(
        self, stop: QTreeWidgetItem | None = None
    ) -> list[tuple[QTreeWidgetItem | None, int, int]]:
        """``(item, at, length)`` for every row, ending in ``(None, total, 0)``.

        A "Blank up to" row's length is what the rows above it leave to its
        position, which is the one length here that is not the row's own.
        ``stop`` ends the walk before that row, its start as the last ``at`` —
        so a row in the middle of switching is never read.
        """
        out: list[tuple[QTreeWidgetItem | None, int, int]] = []
        at = 0
        for item in self._items():
            if item is stop:
                break
            piece = self._piece_of(item)
            length = max(0, piece.until - at) if piece.pads_until else piece.extent
            out.append((item, at, length))
            at += length
        out.append((None, at, 0))
        return out

    def _items(self) -> list[QTreeWidgetItem]:
        root = self._list.invisibleRootItem()
        return [root.child(i) for i in range(root.childCount())]

    def _piece_of(self, item: QTreeWidgetItem) -> CompositePiece:
        """One row as a piece — the inverse of :meth:`_append`.

        Every row is carried through **whole**, range and measurement included:
        this dialog reads no bytes, so it is in no position to re-answer either,
        and rebuilding the piece from the columns would lose the range a project
        stated.

        A blank row's size is the one thing it does own — its length spin, or
        its position — so that alone is written over the row's original piece,
        with the other set to 0. Building a fresh one instead would drop an
        assembled pad's ``measured``, and OK on an untouched list would then
        differ from the entry it was opened on and land a no-op on the undo
        stack.
        """
        original = item.data(1, Qt.ItemDataRole.UserRole)
        entry = item.data(0, Qt.ItemDataRole.UserRole)
        if entry is None:
            cell = self._list.itemWidget(item, 2)
            if cell.up_to():
                return replace(original, length=0, until=cell.target.value())
            spin = self._list.itemWidget(item, 3)
            return replace(original, length=spin.value(), until=0)
        return original

    def pieces(self) -> tuple[CompositePiece, ...]:
        """The rows as pieces, in order — what OK returns."""
        return tuple(self._piece_of(item) for item in self._items())

    # -- reacting -----------------------------------------------------------
    def is_palette(self) -> bool:
        """Whether the view is to read as a colour table — the combo's answer."""
        return bool(self._reading.currentData())

    def _on_reading_changed(self) -> None:
        """Re-count the second position column in the unit the new reading uses.

        A colour table's unit is a colour word and a tile window's a tile, and
        the two are different sizes — so the column, its heading, the total and
        a blank run's step all change with it.
        """
        unit_bytes, self._unit_label = self._measure_unit(self.is_palette())
        self._unit_bytes = max(1, unit_bytes)
        self._list.headerItem().setText(1, self._unit_label)
        for item in self._items():
            for column in (2, 3):
                widget = self._list.itemWidget(item, column)
                if isinstance(widget, _BlankCell):
                    widget.target.setSingleStep(self._unit_bytes)
                elif isinstance(widget, QSpinBox):
                    widget.setSingleStep(self._unit_bytes)
        self._refresh()

    def _refresh(self) -> None:
        """Re-run the two position columns and the notes under the list.

        Every row's position depends on every row before it, so this recomputes
        the whole column rather than patching one cell: a move or a removal
        changes the answer for everything after it, which is precisely the thing
        the columns exist to show.
        """
        *rows, (_none, at, _zero) = self._layout()
        for item, start, length in rows:
            piece = self._piece_of(item)
            # Hex for the byte, because that is how an upload table is written;
            # decimal for the tile, because that is how a cell counts. A run that
            # does not land on a tile boundary says so with a "+", which is the
            # only warning the dialog can give without reading anything.
            item.setText(0, format_hex(start))
            tile, over = divmod(start, self._unit_bytes)
            item.setText(1, f"{tile}+" if over else str(tile))
            text, tip, ink = "", "", None
            if piece.pads_until and start > piece.until:
                # The rows above already end past the position, and the view
                # will not cut them short: the run is empty, and every row
                # after it is further on than this one asked for.
                past = format_hex(start - piece.until, None)
                text = f"{format_hex(0)}  {past} past it"
                tip = (
                    f"The rows above end {past} bytes past\n"
                    f"{format_hex(piece.until)}, so this run is empty"
                )
                ink = QBrush(WARNING_INK)
            elif not piece.is_pad or piece.pads_until:
                text = format_hex(length)
            item.setText(3, text)
            item.setToolTip(3, tip)
            item.setData(3, Qt.ItemDataRole.ForegroundRole, ink)
        tiles = counted(at // self._unit_bytes, self._unit_label.lower())
        self._total.setText(f"{format_hex(at, None)} bytes ({tiles})")
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        item = self._list.currentItem()
        rows = self._items()
        at = rows.index(item) if item in rows else -1
        self._up.setEnabled(at > 0)
        self._down.setEnabled(0 <= at < len(rows) - 1)
        self._remove.setEnabled(at >= 0)

    def _current_row(self) -> int:
        """Which row is selected, or -1 — the index every gesture below works in."""
        rows = self._items()
        item = self._list.currentItem()
        return rows.index(item) if item in rows else -1

    def _rebuild(self, pieces: list[CompositePiece], select: int) -> None:
        """Replace every row with ``pieces`` and land the selection on ``select``.

        Reordering and removal both go through this rather than shuffling
        :class:`QTreeWidgetItem`\\ s in place, because a blank row's spin box is a
        *widget attached to a position* — Qt does not carry it along when the item
        under it moves. Rebuilding makes the rows a plain function of the list,
        which is one behaviour to get right instead of one per gesture.

        **The scroll position is held still across it.** Every ``select_only``
        below asks the view to scroll that row into sight, and a rebuild makes one
        per row — so nudging a row one place with Move up threw the list to the
        end and back. What the gesture is for is comparing a row against its
        neighbours, which needs the list exactly where it was left.
        """
        scrolled = self._list.verticalScrollBar().value()
        self._list.clear()
        for piece in pieces:
            self._append(piece)
        rows = self._items()
        if rows:
            select_only(self._list, rows[min(max(select, 0), len(rows) - 1)])
        self._refresh()
        self._list.verticalScrollBar().setValue(scrolled)

    def _move(self, step: int) -> None:
        at = self._current_row()
        target = at + step
        pieces = list(self.pieces())
        if at < 0 or not 0 <= target < len(pieces):
            return
        pieces[at], pieces[target] = pieces[target], pieces[at]
        self._rebuild(pieces, target)

    def _remove_selected(self) -> None:
        at = self._current_row()
        if at < 0:
            return
        pieces = list(self.pieces())
        del pieces[at]
        self._rebuild(pieces, at)

    def _validate_and_accept(self) -> None:
        name = self._name.text().strip()
        if not name:
            self._error.fail("A composite needs a name — it has no file to borrow.")
            return
        self._params = CompositeParams(name, self.pieces(), self.is_palette())
        self.accept()

    @staticmethod
    def get_composite(parent: QWidget | None, **options: Any) -> CompositeParams | None:
        """Run the dialog modally; the validated parameters, or None on cancel.

        ``options`` are the dialog's own keywords.
        """
        return run_modal(CompositeDialog(parent=parent, **options), lambda d: d._params)
