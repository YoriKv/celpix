"""The slice dialog: what a region holds, where it is, and how it is unpacked.

One dialog serves both creating a slice (New Slice) and editing an existing
one's coordinates — the caller sets the ``title`` and prefills the fields.
Offsets and lengths follow the app-wide address-box convention (``parse_hex``):
bare digits are hex, ``$``/``0x`` prefixes accepted — ``10`` must mean the same
thing here as in the navbar. Validation happens on OK and keeps the dialog open
with an inline message, so a typo never silently creates a wrong slice.

**Content** is the one field only a *new* slice offers (``choose_content``). A
slice inherits its parent's reading by default, which is right for the common
case and wrong for the one this row exists for: a ROM is opened as pixels, and
the map that draws them is a region of that same ROM
(``docs/design/tilemap-entry.md`` §2). Editing an existing slice does not offer
it — that would re-read a live entry as another kind of thing, taking its
binding, its section in the Files list and its session with it — so the value is
carried through unchanged there instead.

**Inputs** is the line under Compression, and the badge beside the picker that
edits it. What a codec needs from outside the slice — a code table, an output
size — is as much a part of unpacking these bytes as the codec itself, so the
one screen that describes the rest of the slice reaches it too
(``docs/design/plugin-inputs.md``). The badge opens the Inputs window over this
dialog, on the codec *selected here* rather than the one the entry reads with
today; it comes up application-modal, because a window merely stacked above a
modal dialog is drawn and then ignores every click. The line is re-read whenever
this dialog is activated again, since that apply lands behind its back.

**Spare room** appears only once a compression scheme is chosen, because it only
means something there: a re-packed blob is the length its compressor makes it,
and nothing else on this dialog can produce a result shorter than the slot it
goes back into (:class:`~celpix.pipeline.pathway.SlotFill`). Hidden rather than
disabled — a control that can never apply to what is being described is one
question fewer, not a greyed-out one.

**Size** is the edit-only row that sits beside it, under the same rule: it
counts the tiles (or cells) a *compressed* slice unpacks to, and changing it
grows the payload with blank ones or drops the last ones, then re-packs it into
the slot. A raw slice has no such row — its Length already is its size. The
count is measured under the compression the slice has *now*, so choosing a
different scheme in the same dialog greys it out rather than resizing a region
whose reading is about to change underneath it. The slot itself stays the
Length above: a stream that no longer fits is refused at OK time by the
caller, and widening Length over free space after the slice is how it gets
room (``docs/design/slices-and-parents.md`` §5).

**Match parent size** hands the Length to the parent: the slice runs from its
offset to the end of whatever it was cut from, and follows it when that is
resized (:attr:`~celpix.project.workspace.Entry.match_parent`). Length is greyed
while it is checked and shows what the parent measures now, tracking the offset,
so the box always says what the slice will read; unchecking gives back whatever
was typed there before.

**Length is never blank**, because a slice without one has no slot to write back
into. The dialog measures it instead wherever the codec can: when the Offset,
the Compression or that codec's inputs change under a codec that marks its own
end — or Match parent size is unchecked onto a blank Length — the structure at
the offset is decoded to that end and Length takes its size. A codec with
**no** end marker cannot say where its stream stops, so its Length is the
user's, and **Next Valid** beside it grows the Length to the next point where
the stream decodes whole — every byte used and whole tiles out — since nearly
any length of such a stream decodes to *something*. And whatever the Length, a
line under the form warns when the slice as described would not decompress —
or, where the measure found no structure at the offset, says why, rather than
leaving a blank Length for OK to refuse as merely missing. All three ask
the window through ``probe`` (:class:`SliceProbe`), which reads the would-be
slice exactly as opening it would; a dialog built without one (a test) offers
none of them.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from os.path import basename, getsize
from typing import Any

from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QToolButton,
    QWidget,
)

from celpix.core.address import format_hex
from celpix.core.capabilities import ContentKind
from celpix.core.errors import Stage
from celpix.pipeline.pathway import DEFAULT_SLOT_FILL, SlotFill
from celpix.plugins.base import NO_COMPRESSION, NO_RESHAPE
from celpix.plugins.registry import Registry
from celpix.project.workspace import SliceParams, default_slice_name
from celpix.ui.icon_font import icon_qicon
from celpix.ui.icons import Icon
from celpix.ui.searchable_combo import (
    SearchableComboBox,
    fill_grouped,
    plugin_rows,
    with_uninstalled,
)
from celpix.ui.size_row import GROWTH_TIPS, UnitCountRow
from celpix.ui.theme import WARNING_INK, set_ink
from celpix.ui.widgets import (
    PRESET_COMBO_WIDTH,
    SHORT_COMBO_WIDTH,
    CompactComboBox,
    ErrorLabel,
    add_form_row,
    dialog_buttons,
    hex_field,
    hex_value,
    run_modal,
)

__all__ = ["SliceDialog", "SliceParams", "SliceProbe", "validate_slice_region"]

# How long Next Valid keeps growing the Length before it reports what it reached.
# Every step is a whole read of the would-be slice, so the walk is bounded by
# time rather than by bytes, which would be seconds on one codec and minutes on
# another.
NEXT_VALID_BUDGET_S = 2.0
# How long the fields have to sit still before the slice is read again: each
# read decodes the whole structure, which should not happen per keystroke.
CHECK_DELAY_MS = 250


@dataclass(frozen=True)
class SliceProbe:
    """What reading a would-be slice gives — the window's answer to ``probe``.

    ``error`` is why the read fails, in the plugin's own words, and ``""`` when it
    reads. ``consumed`` is how many compressed bytes the decode used and
    ``complete`` whether the codec reported reaching its own end; ``whole_tiles``
    whether the output is a non-empty whole number of the parent's pixel tiles.
    """

    error: str = ""
    consumed: int | None = None
    complete: bool = False
    whole_tiles: bool = False


# What the Size row counts, per kind a slice can unpack to. The last line is
# the slice's own: unlike a file, a compressed slice sits in a slot.
_SIZE_TIPS = {
    kind: f"{noun} the slice unpacks to\n{GROWTH_TIPS[kind]}\n"
    "The re-packed stream must still fit Length"
    for kind, noun in ((ContentKind.PIXELS, "Tiles"), (ContentKind.TILEMAP, "Cells"))
}


def validate_slice_region(
    offset: int | None,
    length: int | None,
    *,
    region_size: int,
    matched: bool,
    length_typed: bool,
    noun: str,
) -> tuple[int, int | None] | str:
    """``(offset, length)`` a slice may be cut at, or why it may not.

    The dialog's whole region check, kept apart from the widgets so it reads as
    the rules it is. ``offset``/``length`` are the parsed boxes (``None`` where
    blank or unreadable), ``region_size`` what the offsets count in, ``matched``
    whether Match parent size owns the length, ``length_typed`` whether the
    Length box held anything, and ``noun`` names the region in a message
    ("the file's", "the region's", a parent slice's).
    """
    if offset is None:
        return "Offset is not a valid address."
    if matched:
        # The parent's answer, not the box's: the box shows it, but it is
        # measured again here so a file that changed while the dialog was open
        # cannot hand back a length it no longer has.
        length = region_size - offset if offset < region_size else None
    elif not length_typed:
        # Every slice is bounded: the bound is the slot its writes go back
        # into. A codec that marks its own end has it measured into the box
        # (see the module docstring), so blank means it has not been found.
        return "A slice needs a length."
    elif length is None or length <= 0:
        return "Length is not a valid byte count."
    if offset >= region_size or (length is not None and offset + length > region_size):
        return f"Region runs past {noun} end ({format_hex(region_size, None)} bytes)."
    return offset, length


def _pinned(*widgets: QWidget) -> QWidget:
    """``widgets`` in a row, left-aligned, keeping their own stated widths.

    A :class:`~celpix.ui.widgets.CompactComboBox` only states a *hint*, and a
    ``QFormLayout``'s field column stretches — so a picker dropped straight into
    one is pulled to whatever the widest row made the dialog, and the four
    pickers here end up four different widths. The trailing stretch is what makes
    the stated number the width on screen; the popup still opens at the full
    content width, which is where a long preset name has to be readable anyway.
    """
    holder = QWidget()
    row = QHBoxLayout(holder)
    row.setContentsMargins(0, 0, 0, 0)
    row.setSpacing(2)  # no gap: a picker and its badge read as one control
    for widget in widgets:
        row.addWidget(widget)
    row.addStretch(1)
    holder.setToolTip(widgets[0].toolTip())
    return holder


class SliceDialog(QDialog):
    def __init__(
        self,
        registry: Registry,
        *,
        paths: tuple[str, ...],
        offset: int = 0,
        length: int | None = None,
        compression_id: str = NO_COMPRESSION,
        reshape_id: str = NO_RESHAPE,
        slot_fill: SlotFill = DEFAULT_SLOT_FILL,
        match_parent: bool = False,
        name: str = "",
        title: str = "New Slice",
        content_kind: ContentKind = ContentKind.PIXELS,
        choose_content: bool = False,
        inputs_hint: Callable[[str], str] | None = None,
        edit_inputs: Callable[[SliceDialog, str], None] | None = None,
        units: int | None = None,
        codec_id: str = "",
        extent: int | None = None,
        source: str = "",
        probe: Callable[[int, int | None, str, str], SliceProbe] | None = None,
        has_end: Callable[[str], bool] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        # ``probe(offset, length, compression_id, reshape_id)`` reads the slice
        # these fields describe as opening it would (``length`` None: to the end
        # of the parent), and ``has_end(compression_id)`` says whether a codec
        # marks its own end under the parent's bindings. Both from the window;
        # without them Length is neither measured nor checked.
        self._probe = probe
        self._has_end = has_end
        # Set when Offset or Compression moved: the next check measures Length
        # afresh before checking it. Set at the start too when nothing is
        # prefilled, so a codec with an end fills it in on open.
        self._measure_due = length is None
        self._filling = False
        # What the codec reads with — its inputs line and whether it marks an
        # end — as last seen, so a return from the inputs editor can tell an
        # edit (which owes a fresh measure) from mere refocusing (which must not
        # overwrite a Length the user typed).
        self._reading_seen: tuple[str, str, bool] | None = None
        # One line per codec about what it needs from outside the slice, or
        # ``""`` for one that needs nothing — the row below shows or hides on it.
        self._inputs_hint = inputs_hint
        # What the badge beside the Compression picker opens; ``None`` leaves the
        # inputs line read-only, which is what a dialog with no window behind it
        # (a bare construction in a test) gets.
        self._edit_inputs = edit_inputs
        self.setWindowTitle(f"{title} - {source or basename(paths[0])}")
        # Every file of the parent's region: offsets address the concatenation
        # (:class:`~celpix.plugins.base.FileRef`), so bounding them against the
        # first chip alone would put most of a several-chip region out of reach.
        self._paths = paths
        # A **nested** slice's offsets count in its parent slice's decoded bytes
        # rather than in any file, so the files' size bounds nothing: ``extent``
        # is that buffer's length, and what the offsets are checked against in
        # its place. ``source`` names the parent slice where the title would
        # otherwise name the file its chain ends at.
        self._extent = extent
        self._source = source
        self._params: SliceParams | None = None
        # The Size row (``units``, measured by ``codec_id``) counts what the
        # slice unpacks to under the compression it has *now*; ``None`` (New
        # Slice, or a count nobody could take) leaves the row out entirely.
        self._compression_before = compression_id

        # Echoed back untouched when the row is not offered, so an edit round-trips
        # the entry's own kind rather than resetting it to the default.
        self._content_kind = content_kind
        self._content: QComboBox | None = None
        if choose_content:
            self._content = CompactComboBox(SHORT_COMBO_WIDTH)
            self._content.setToolTip(
                "Content of the region:\n"
                "• Pixels - tile graphics\n"
                "• Tilemap - indices into tiles stored elsewhere"
            )
            for label, data in (
                ("Pixels", ContentKind.PIXELS),
                ("Tilemap", ContentKind.TILEMAP),
            ):
                self._content.addItem(label, data)
            at = self._content.findData(content_kind)
            self._content.setCurrentIndex(max(0, at))

        self._name = QLineEdit(name)
        self._name.setToolTip("Name in the Files list\nBlank uses the placeholder")
        # A nested slice's offset counts in its parent's unpacked bytes, not in
        # any file, so the tooltip says which the box is counting in.
        self._offset = hex_field(
            "Start, in the parent slice's unpacked bytes"
            if extent is not None
            else "Start, as an offset into the file",
            offset,
        )
        self._length = hex_field(
            "Byte length\n"
            "Under a codec that marks its own end, measured from the\n"
            "structure at Offset whenever Offset, Compression\n"
            "or the codec's inputs change",
            length,
        )
        self._next_valid = QPushButton("Next Valid")
        self._next_valid.setToolTip(
            "Grow Length to the next point where the stream decodes\n"
            "whole: every byte used, and whole tiles out\n"
            "For a codec with no end marker, whose stream cannot\n"
            "say where it stops"
        )
        self._next_valid.setAutoDefault(False)
        self._next_valid.clicked.connect(self._on_next_valid)
        # Length keeps the form's full width and the button sits at its right.
        self._length_row = QWidget()
        length_row = QHBoxLayout(self._length_row)
        length_row.setContentsMargins(0, 0, 0, 0)
        length_row.addWidget(self._length, 1)
        length_row.addWidget(self._next_valid)
        self._match_parent = QCheckBox("Match parent size")
        self._match_parent.setToolTip(
            "Run to the end of the parent and follow its resizes\n"
            "Length is then measured from the parent"
        )
        self._match_parent.setChecked(match_parent)
        # What Length held before the box took it over, handed back on uncheck —
        # ``None`` while the typed value is the one showing.
        self._typed_length: str | None = None

        self._reshape = SearchableComboBox(PRESET_COMBO_WIDTH)
        self._reshape.setToolTip(
            "Byte reordering undone on load, e.g. a plane-per-chip\n"
            "split or an interleave\n"
            "Applies to the whole region, before decompression"
        )

        self._decompress = SearchableComboBox(PRESET_COMBO_WIDTH)
        self._decompress.setToolTip("Decompress with this codec on load")
        for combo, stage, held in (
            (self._reshape, Stage.RESHAPE, reshape_id),
            (self._decompress, Stage.COMPRESSION, compression_id),
        ):
            rows = plugin_rows(registry.plugins(stage))
            fill_grouped(combo, with_uninstalled(rows, registry, stage, held), held)

        self._slot_fill = CompactComboBox(SHORT_COMBO_WIDTH)
        self._slot_fill.setToolTip(
            "Fill for the end of the region when a re-packed stream\n"
            "is shorter than the one it replaces:\n"
            "• Keep Bytes - leave the old stream's tail\n"
            "• Fill w/ $FF - erased ROM\n"
            "• Fill w/ $00 - zero padding"
        )
        for label, data in (
            ("Keep Bytes", SlotFill.KEEP),
            ("Fill w/ $FF", SlotFill.FF),
            ("Fill w/ $00", SlotFill.ZERO),
        ):
            self._slot_fill.addItem(label, data)
        self._slot_fill.setCurrentIndex(max(0, self._slot_fill.findData(slot_fill)))

        # The Size row, where there is a count to offer; ``_size_row`` is the
        # form's field either way, so the row can be hidden without a special
        # case for its absence.
        self._size: UnitCountRow | None = None
        if units is not None and content_kind in _SIZE_TIPS:
            self._size = UnitCountRow(
                content_kind,
                codec_id,
                registry,
                units,
                _SIZE_TIPS[content_kind],
                self._refresh_size,
                noun="bytes unpacked",
            )
            self._size_row = _pinned(self._size.spin, self._size.note)
            self._size_caption = self._size.caption.text()
        else:
            self._size_row = QWidget()
            self._size_caption = "Size:"

        # The badge the codecs toolbar wears beside its own compression picker,
        # doing the same job here: a codec's inputs are as much a part of "how
        # these bytes are unpacked" as the codec itself, so the one screen that
        # describes the rest of a slice has to be able to reach them. It opens
        # the *dialog's* codec, not the entry's — the picker may have been moved
        # and not yet OK'd, and binding under the codec being chosen is the whole
        # point of the badge being here rather than only on the toolbar.
        self._inputs_badge = QToolButton()
        self._inputs_badge.setAutoRaise(True)
        self._inputs_badge.setIcon(
            icon_qicon(Icon.INPUTS, self.palette(), ratio=self.devicePixelRatioF())
        )
        self._inputs_badge.setFixedHeight(self._decompress.sizeHint().height())
        self._inputs_badge.setToolTip(
            "Edit the inputs this codec reads from elsewhere in the file"
        )
        self._inputs_badge.clicked.connect(self._on_edit_inputs)

        # Read-only: what the slice will be created with (a file's preview
        # bindings) or currently binds — the badge above is the editor.
        self._inputs = QLabel()
        # Wrapped: a codec with many inputs makes one long "; "-joined line,
        # which unwrapped would set the whole dialog's width.
        self._inputs.setWordWrap(True)
        self._inputs.setToolTip(
            "Inputs this codec reads from elsewhere in the file,\n"
            "and where the slice binds them\n"
            "An unbound required input opens the slice degraded"
        )

        self._error = ErrorLabel()
        # Not an error: OK still creates the slice, which then opens with a
        # mark on its row. The line is what saves the round trip.
        self._warning = QLabel()
        self._warning.setWordWrap(True)
        set_ink(self._warning, WARNING_INK)
        self._warning.hide()
        self._check_timer = QTimer(self)
        self._check_timer.setSingleShot(True)
        self._check_timer.setInterval(CHECK_DELAY_MS)
        self._check_timer.timeout.connect(self._run_checks)

        # The name placeholder previews the generated default and tracks the
        # coordinate fields, so leaving the name blank never surprises.
        self._offset.textChanged.connect(self._refresh_placeholder)
        self._length.textChanged.connect(self._refresh_placeholder)
        self._reshape.currentIndexChanged.connect(self._refresh_placeholder)
        self._decompress.currentIndexChanged.connect(self._refresh_placeholder)
        self._refresh_placeholder()

        # Every picker in a holder of its own, so the column of them is one
        # width rather than the form's (see :func:`_pinned`); the rows that hide
        # are addressed through the holder, since that is what the form knows.
        content_row = None if self._content is None else _pinned(self._content)
        reshape_row = _pinned(self._reshape)
        codec_row = _pinned(self._decompress, self._inputs_badge)
        self._slot_fill_row = _pinned(self._slot_fill)

        form = QFormLayout(self)
        # First, because it decides what the rest of the dialog is describing —
        # and, unlike the coordinates, it is the one field the parent's answer can
        # be wrong about.
        if content_row is not None:
            add_form_row(form, "Content:", content_row, buddy=self._content)
        add_form_row(form, "Name:", self._name)
        add_form_row(form, "Offset:", self._offset)
        add_form_row(form, "Length:", self._length_row, buddy=self._length)
        form.addRow("", self._match_parent)
        add_form_row(form, "Reshape:", reshape_row, buddy=self._reshape)
        add_form_row(form, "Compression:", codec_row, buddy=self._decompress)
        add_form_row(form, "Inputs:", self._inputs)
        add_form_row(form, "Spare room:", self._slot_fill_row, buddy=self._slot_fill)
        add_form_row(
            form,
            self._size_caption,
            self._size_row,
            buddy=self._size.spin if self._size is not None else None,
        )
        form.addRow(self._warning)
        form.addRow(self._error)
        # Connected here rather than beside the other combo signals above,
        # because the row can only be shown or hidden once it is in a layout.
        self._form = form
        self._decompress.currentIndexChanged.connect(self._sync_slot_fill_row)
        self._decompress.currentIndexChanged.connect(self._sync_inputs_row)
        self._decompress.currentIndexChanged.connect(self._refresh_size)
        self._sync_slot_fill_row()
        self._sync_inputs_row()
        self._refresh_size()
        self._match_parent.toggled.connect(self._sync_length)
        self._offset.textChanged.connect(self._sync_length)
        self._sync_length()
        # A message about a field the user has since changed would read as a
        # complaint about the new value, so any edit the checks read takes it down.
        for line in (self._offset, self._length):
            line.textChanged.connect(self._error.dismiss)
        self._match_parent.toggled.connect(self._error.dismiss)
        for combo in (self._reshape, self._decompress):
            combo.currentIndexChanged.connect(self._error.dismiss)
        self._offset.textChanged.connect(self._schedule_measure)
        self._decompress.currentIndexChanged.connect(self._schedule_measure)
        self._length.textChanged.connect(self._schedule_check)
        self._reshape.currentIndexChanged.connect(self._schedule_check)
        self._match_parent.toggled.connect(self._schedule_check)
        self._decompress.currentIndexChanged.connect(self._sync_next_valid)
        self._decompress.currentIndexChanged.connect(self._note_reading)
        self._sync_next_valid()
        self._note_reading()
        dialog_buttons(self, form, self._validate_and_accept)
        if self._probe is not None:
            self._check_timer.start()

    def _codec_has_end(self, compression_id: str) -> bool:
        return self._has_end is not None and self._has_end(compression_id)

    def _sync_next_valid(self, *_args: object) -> None:
        """Offer Next Valid only for a compressed slice whose codec has no end:
        under one that marks its end the Length is measured instead, and a raw
        slice's every length is valid."""
        compression_id = self._decompress.currentData()
        self._next_valid.setVisible(
            self._probe is not None
            and compression_id != NO_COMPRESSION
            and not self._codec_has_end(compression_id)
        )

    def _reading_now(self) -> tuple[str, str, bool]:
        """The selected codec, its inputs line and whether it marks its end."""
        compression_id = self._decompress.currentData()
        hint = (
            self._inputs_hint(compression_id) if self._inputs_hint is not None else ""
        )
        return compression_id, hint, self._codec_has_end(compression_id)

    def _note_reading(self, *_args: object) -> None:
        # A codec change schedules its own measure; this only keeps the record
        # current so refresh_inputs compares against the codec now selected.
        self._reading_seen = self._reading_now()

    def _schedule_measure(self, *_args: object) -> None:
        self._measure_due = True
        self._schedule_check()

    def _schedule_check(self, *_args: object) -> None:
        # Length set by the measure itself is checked there, not again here.
        if self._probe is not None and not self._filling:
            self._check_timer.start()

    def _set_length(self, length: int) -> None:
        self._filling = True
        try:
            self._length.setText(format_hex(length, prefix=False))
        finally:
            self._filling = False

    def _region_or_none(self) -> tuple[int, int | None] | None:
        """The fields' region when OK would accept it, else ``None`` — OK says
        why, and a read of a region it would refuse proves nothing."""
        try:
            size = self._region_size()
        except OSError:
            return None
        region = validate_slice_region(
            hex_value(self._offset),
            hex_value(self._length),
            region_size=size,
            matched=self._match_parent.isChecked(),
            length_typed=bool(self._length.text().strip()),
            noun="",
        )
        return None if isinstance(region, str) else region

    def _run_checks(self) -> None:
        """Measure Length where it is due, then warn if the slice won't read."""
        if self._probe is None:
            return
        offset = hex_value(self._offset)
        compression_id = self._decompress.currentData()
        reshape_id = self._reshape.currentData()
        measured: SliceProbe | None = None
        if self._measure_due and offset is not None:
            self._measure_due = False
            # A reshape is laid over the whole region, so its Length defines the
            # bytes being decoded: there is no end to measure under one.
            if (
                not self._match_parent.isChecked()
                and compression_id != NO_COMPRESSION
                and reshape_id == NO_RESHAPE
                and self._codec_has_end(compression_id)
            ):
                QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
                try:
                    found = self._probe(offset, None, compression_id, reshape_id)
                finally:
                    QApplication.restoreOverrideCursor()
                if not (found.complete and found.consumed):
                    # Said here, or Length stays blank with nothing to say why
                    # until OK refuses it as merely missing.
                    reason = found.error or "it never reaches its end marker"
                    self._warning.setText(
                        f"No structure decodes at this offset: {reason}"
                    )
                    self._warning.show()
                    return
                self._set_length(found.consumed)
                measured = found
        region = self._region_or_none()
        if (
            region is None
            or region[1] is None
            or (compression_id == NO_COMPRESSION and reshape_id == NO_RESHAPE)
        ):
            self._warning.hide()
            return
        if measured is not None and region == (offset, measured.consumed):
            # The measure decoded exactly these bytes to the codec's own end,
            # so reading them again bounded by that length can only agree.
            result = measured
        else:
            result = self._probe(region[0], region[1], compression_id, reshape_id)
        if result.error:
            self._warning.setText(f"This slice will not decompress: {result.error}")
            self._warning.show()
        else:
            self._warning.hide()

    def _on_next_valid(self) -> None:
        """Grow Length a byte at a time until the stream decodes whole.

        Whole is every byte of the Length used — the decode ended on a packet
        boundary rather than stopping short of a cut one — and, for pixels, a
        whole number of tiles out. The walk is time-boxed
        (:data:`NEXT_VALID_BUDGET_S`); one that runs out leaves Length as it
        was and says how far it looked.
        """
        if self._probe is None:
            return
        offset = hex_value(self._offset)
        if offset is None:
            self._error.fail("Offset is not a valid address.")
            return
        try:
            size = self._region_size()
        except OSError as exc:
            self._error.fail(f"Cannot stat the file: {exc}")
            return
        compression_id = self._decompress.currentData()
        reshape_id = self._reshape.currentData()
        pixels = self._chosen_kind() is ContentKind.PIXELS
        length = hex_value(self._length) or 0
        deadline = time.monotonic() + NEXT_VALID_BUDGET_S
        n = length
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            while offset + n < size and time.monotonic() < deadline:
                n += 1
                result = self._probe(offset, n, compression_id, reshape_id)
                if (
                    not result.error
                    and result.consumed == n
                    and (result.whole_tiles or not pixels)
                ):
                    # The walk just read this length whole, so it is neither
                    # checked again nor left under an earlier warning. Match
                    # parent size cannot be checked here: it disables the button.
                    self._set_length(n)
                    self._warning.hide()
                    if not self._measure_due:
                        self._check_timer.stop()
                    return
        finally:
            QApplication.restoreOverrideCursor()
        where = "the end of the parent" if offset + n >= size else format_hex(n)
        self._warning.setText(
            f"No length from {format_hex(length + 1)} to {where} decodes whole."
        )
        self._warning.show()

    def _chosen_kind(self) -> ContentKind:
        """The Content the slice will have: the row's choice, or the carried
        kind where the row is not offered.

        Back through the enum: ``ContentKind`` is str-valued, and a round trip
        through a QVariant hands the bare string back — which compares equal to
        the member but fails every ``is`` test the window gates on.
        """
        if self._content is None:
            return self._content_kind
        return ContentKind(self._content.currentData())

    def _region_size(self) -> int:
        """How many bytes the slice's offsets count in: the parent slice's
        decoded buffer for a nested slice, the files' joined size otherwise.
        Raises ``OSError`` where a file cannot be stat'ed."""
        if self._extent is not None:
            return self._extent
        return sum(getsize(path) for path in self._paths)

    def _sync_length(self, *_args: object) -> None:
        """Grey Length under Match parent size and show what the parent gives.

        Blank while the offset is not a position inside the parent: there is no
        length to show, and OK says why.
        """
        matched = self._match_parent.isChecked()
        self._length.setEnabled(not matched)
        # Next Valid grows the Length the parent now owns, from a start already
        # at the parent's end: it could only report that nothing decodes.
        self._next_valid.setEnabled(not matched)
        if not matched:
            if self._typed_length is not None:
                if not self._typed_length.strip():
                    # Back to a blank box, which a codec with an end fills in;
                    # one the user typed is theirs and is not re-measured.
                    self._measure_due = True
                self._length.setText(self._typed_length)
                self._typed_length = None
            return
        if self._typed_length is None:
            self._typed_length = self._length.text()
        offset = hex_value(self._offset)
        try:
            size = self._region_size()
        except OSError:
            size = None  # OK says so, in the stat's own words
        if offset is None or size is None or offset >= size:
            self._length.setText("")
            return
        self._length.setText(format_hex(size - offset, prefix=False))

    def _sync_inputs_row(self) -> None:
        """Show the inputs line, and the badge that edits it, only under a codec
        that declares any."""
        hint = (
            self._inputs_hint(self._decompress.currentData())
            if self._inputs_hint is not None
            else ""
        )
        self._inputs.setText(hint)
        self._form.setRowVisible(self._inputs, bool(hint))
        # Absent rather than greyed where there is no editor to open — the line
        # it would have edited is read-only either way, and a button that can
        # never do anything is one question more, not one fewer.
        self._inputs_badge.setVisible(bool(hint) and self._edit_inputs is not None)

    def refresh_inputs(self) -> None:
        """Re-read the inputs line — what it describes was edited elsewhere.

        Whether the codec marks its end can turn on those inputs (LZW's end
        code), so Next Valid is re-offered and, where the reading did change,
        Length measured afresh as for a change of codec.
        """
        self._sync_inputs_row()
        self._sync_next_valid()
        reading = self._reading_now()
        if reading != self._reading_seen:
            self._reading_seen = reading
            self._schedule_measure()

    def changeEvent(self, event: QEvent) -> None:  # Qt override
        super().changeEvent(event)
        if event.type() == QEvent.Type.ActivationChange and self.isActiveWindow():
            # The editor the badge opens is a separate window applying to the
            # entry behind this dialog's back, so the line is re-read when focus
            # comes back rather than being pushed at us from the main window.
            self.refresh_inputs()

    def _on_edit_inputs(self) -> None:
        if self._edit_inputs is not None:
            self._edit_inputs(self, self._decompress.currentData())

    def _sync_slot_fill_row(self) -> None:
        """Show Spare room only under a compression scheme — see the module docs.

        The value is left alone while hidden, so a slice that had one and is
        switched to raw carries it back out unchanged rather than being reset by
        a row the user was not shown.
        """
        self._form.setRowVisible(
            self._slot_fill_row, self._decompress.currentData() != NO_COMPRESSION
        )

    @property
    def _size_units(self):  # noqa: ANN202 — QSpinBox | None
        """The Size row's spin, where there is one."""
        return self._size.spin if self._size is not None else None

    def _refresh_size(self, *_args: object) -> None:
        """Show the size row under a compression scheme, and say what it comes to.

        Greyed rather than hidden when the scheme was changed here: the row is
        still the right question, it just cannot be answered until the new
        reading is applied.
        """
        compressed = self._decompress.currentData() != NO_COMPRESSION
        self._form.setRowVisible(self._size_row, self._size is not None and compressed)
        if self._size is None:
            return
        if self._decompress.currentData() != self._compression_before:
            self._size.show_reason("Apply the new compression first.")
        else:
            self._size.show_bytes()

    def resize_units(self) -> int | None:
        """The count to resize to, or ``None`` where no resize was asked for.

        Compared in bytes (:meth:`UnitCountRow.resize_units`), so a count that
        works out to the length the slice already unpacks to asks for nothing.
        """
        if self._size is None or self._decompress.currentData() == NO_COMPRESSION:
            return None
        return self._size.resize_units()

    def _refresh_placeholder(self) -> None:
        offset = hex_value(self._offset)
        if offset is None:
            return  # keep the last valid preview while the offset is mid-edit
        length = hex_value(self._length)
        self._name.setPlaceholderText(
            default_slice_name(
                offset,
                length,
                self._decompress.currentData(),
                self._reshape.currentData(),
            )
        )

    def _validate_and_accept(self) -> None:
        # A measure still waiting out its delay is owed before OK reads Length:
        # an OK straight after choosing the codec would otherwise find it blank.
        if self._check_timer.isActive():
            self._check_timer.stop()
            self._run_checks()
        if self._extent is not None:
            noun = f"{self._source or 'parent slice'}'s"
        else:
            noun = "the region's" if len(self._paths) > 1 else "the file's"
        try:
            size = self._region_size()
        except OSError as exc:
            self._error.fail(f"Cannot stat the file: {exc}")
            return
        compression_id = self._decompress.currentData()
        reshape_id = self._reshape.currentData()
        matched = self._match_parent.isChecked()
        region = validate_slice_region(
            hex_value(self._offset),
            hex_value(self._length),
            region_size=size,
            matched=matched,
            length_typed=bool(self._length.text().strip()),
            noun=noun,
        )
        if isinstance(region, str):
            self._error.fail(region)
            return
        offset, length = region
        # Default name from the *validated* values, not the placeholder text.
        name = self._name.text().strip() or default_slice_name(
            offset, length, compression_id, reshape_id
        )
        kind = self._chosen_kind()
        self._params = SliceParams(
            name,
            offset,
            length,
            compression_id,
            reshape_id,
            kind,
            # Back through the enum for the same reason ``kind`` is: str-valued,
            # so a QVariant round trip hands back a bare string that compares
            # equal to the member and fails every ``is`` test.
            SlotFill(self._slot_fill.currentData()),
            self.resize_units(),
            matched,
        )
        self.accept()

    @staticmethod
    def get_slice(
        parent: QWidget | None, registry: Registry, **options: Any
    ) -> SliceParams | None:
        """Run the dialog modally; the validated parameters, or None on cancel.

        ``options`` are the dialog's own keywords. ``units`` (with the
        ``codec_id`` that measures it) offers the Size row: what a compressed
        slice unpacks to now. Its answer comes back as
        :attr:`SliceParams.units`, ``None`` unless a different size was asked
        for. ``extent`` and ``source`` are for a slice **nested** in another:
        the length of that slice's decoded bytes, which bounds the offsets in
        place of the files' size, and its name.
        """
        return run_modal(
            SliceDialog(registry, parent=parent, **options), lambda d: d._params
        )
