"""The refresh cycle: current document + view options → what is on screen.

One entry point, :meth:`~RenderingMixin._refresh_view`, which every change that
can alter the picture funnels through — a widget move, an edit, an entry switch,
an undo. It settles the view axes into ``doc.view`` first and then reads the
render back *out* of it, so the stored ``ViewOptions`` is genuinely the input to
what is drawn rather than a mirror that can drift from it.

Decode is **deferred and windowed**: only the visible tiles' bytes are sliced out
and decoded, so the cost of a repaint follows the window rather than the file
(``docs/design/architecture.md`` §2). Two routes reach the canvas from there, and
which one runs is the only thing a rearrangement changes:

- **by bytes** — the ordinary path, and the one the decompression overlay shares
  (:meth:`~RenderingMixin._render_arrangement`): one contiguous window through 2D
  reflow, decode and block layout.
- **by tiles** (:meth:`~RenderingMixin._render_rearranged`) — when a rearrangement
  is in force the window's tiles come from wherever it sends them, which is not a
  contiguous slice, so they are gathered through the same ``_decode_run`` choke
  point every edit resolves the rearrangement with. That shared choke point is what
  keeps what is drawn and what is written in agreement.

The dependent surfaces (palette dock, hex dump, navbar, overlay) are refreshed
from the tail of the same cycle rather than each watching for its own trigger.
"""

from __future__ import annotations

import weakref
from collections.abc import Callable
from dataclasses import replace
from typing import TYPE_CHECKING, TypeVar

from celpix.core.arrangement import BlockLayout, WindowShape, tile_first_pixel
from celpix.core.errors import PipelineError
from celpix.core.palette import Palette
from celpix.core.tilemap import Cell
from celpix.pipeline import pipeline
from celpix.ui import render_bridge
from celpix.ui.canvas import ATTR_FLAGS_BIT, ATTR_PRIORITY_BIT
from celpix.ui.main_window.interpretation import (
    COLS_ASSEMBLED_TIP,
    COLS_CELLS_TIP,
    COLS_FRAMES_TIP,
    COLS_PAGES_TIP,
    COLS_RECORDS_TIP,
    COLS_ROW_PLANE_TIP,
    COLS_STAMPED_TIP,
    COLS_STAMPS_TIP,
    COLS_TIP,
    PALETTE_ROW_CELLS_TIP,
    PALETTE_ROW_DIRECT_TIP,
    PALETTE_ROW_TIP,
)
from celpix.ui.undo_commands import (
    ViewAxisCommand,
    ViewAxisState,
    ViewToggleCommand,
)
from celpix.ui.widgets import signals_blocked

_T = TypeVar("_T")


if TYPE_CHECKING:
    # For the checker only: a mixin is a slice of the window, so its
    # ``self`` is the window, widgets, state and all (see the package
    # docstring). At runtime it is a plain mixin.
    from celpix.ui.main_window.window import MainWindow as _Host
else:
    _Host = object


class RenderingMixin(_Host):
    """Compose and paint the current view, and the surfaces that follow it.

    A slice of :class:`~celpix.ui.main_window.window.MainWindow`, not a
    standalone object: it drives the window's own widgets and its single live
    ``_doc``. See the module docstring for the two render routes, and the
    package docstring for why these are mixins.
    """

    # View > Entire File shows the file from its first tile, but that is a way of
    # looking, not a move: the origin the entry records (and a save writes) stays
    # where the user left it, held here while the lifted window renders from
    # ``_offset``. None whenever the two agree - see :meth:`_refresh_view`.
    _held_offset: int | None = None
    # The render failures already raised as dialogs: the entry they happened on
    # (weakly, so a closed entry's document is not kept alive by it), the reading
    # it was rendered under (:meth:`_render_reading`) and their summaries. A
    # failing codec fails on every repaint - each scroll step, each stroke, and
    # once more in each tool window drawing the same tiles - and one dialog per
    # repaint is a window the user cannot get out of. So each message is shown
    # once per entry and reading, and forgotten when a render succeeds on another
    # entry or another reading, which makes coming back to the failing one news
    # again. See :meth:`_quiet_render`.
    _render_failure: tuple[weakref.ref | None, tuple, set[str]] | None = None

    def _on_view_change(self, *_args) -> None:
        if self._doc is not None:
            self._refresh_view()

    def _axis_slot(self, axis: str) -> Callable[..., None]:
        """A ``valueChanged`` slot that names which axis moved.

        The three spins share one handler, and Qt hands a slot the new *value*
        rather than the sender — so the axis has to be bound at connect time.
        Bound as a closure rather than read back off ``self.sender()`` because
        the name is also the merge key: two adjacent steps coalesce only when
        they answer the same question.
        """
        return lambda *_args: self._on_view_axis_change(axis)

    def _on_view_axis_change(self, axis: str, *_args) -> None:
        """Push one Cols / Rows / Palette Row move; the command does the render.

        The three axes go through here rather than straight to
        :meth:`_on_view_change` because a project file records all three, so a
        nudge of one is a change to the saved document and belongs on the stack
        (:class:`~celpix.ui.undo_commands.ViewAxisCommand`). Every *programmatic*
        write to these spins blocks their signals — a session restore, the
        bitmap-width and tilemap-width settles, the palette-row clamp — so what
        reaches here is a gesture, and the push discipline holds: capture the
        before, push, and let the first ``redo()`` be the apply.

        ``doc.view`` is the before. It is the settled state of the last refresh
        and the spin is the only thing that has moved since, so it holds the two
        axes this gesture did not touch as well as the one it did.
        """
        if self._doc is None or self._applying_undo:
            return
        columns = self._floored_columns(self._columns.value())
        if columns != self._columns.value():
            # Floored here rather than left to the settle: the step has to hold
            # the width the map is drawn at, or a Cols typed between two stamps
            # records a 47 that lands as the 46 already on screen - a step that
            # changes nothing. The spin shows the floor at once, as it would have.
            with signals_blocked(self._columns):
                self._columns.setValue(columns)
        after = ViewAxisState(
            columns,
            self._rows.value(),
            self._palette_row.value(),
            # The position the gesture started from, not a new one: widening the
            # window can put it past the last page, and the refresh the apply
            # runs is what clamps it — the same path the gesture always took.
            self._recorded_offset(),
            self._nudge,
        )
        self._push_view_axes(axis, after)

    def _push_view_axes(self, axis: str, after: ViewAxisState) -> None:
        """Push one move of the view axes to ``after``, as the step named
        ``axis``; nothing when the view already stands there.

        The spins' own push, and the one a programmatic move takes — the
        palette dock's Jump to Source laying the swatches out as its grid — so
        both are steps of the same shape. ``doc.view`` is the before: the
        settled state of the last refresh, framed at the position on screen.
        """
        if self._doc is None or self._applying_undo:
            return
        entry = self._workspace.current
        assert entry is not None  # a document implies a current entry
        view = self._doc.view
        before = ViewAxisState(
            view.columns,
            view.rows,
            view.palette_row,
            self._recorded_offset(),
            self._nudge,
        )
        if before == after:
            return
        self._push_command(
            ViewAxisCommand(self, entry, axis, before=before, after=after)
        )

    def _apply_view_axes(self, state: ViewAxisState) -> None:
        """Land one half of a view-axis command (commands only - gestures push).

        One coherent swap followed by a single refresh, the ``_restore_session``
        pattern: setting the spins one at a time with their signals live would
        re-render three times and push three more commands.
        """
        spins = (
            (self._columns, state.columns),
            (self._rows, state.rows),
            (self._palette_row, state.palette_row),
        )
        with signals_blocked(*(spin for spin, _ in spins)):
            for spin, value in spins:
                spin.setValue(value)
        doc = self._doc
        if doc is not None and doc.assembly_choices:
            # Where Cols is the pages-across control, the width *is* the choice:
            # it goes on the view here so the refresh below lays the pages out at
            # it, and so both directions of the command land it — the project
            # stores the assembly, not the width it implies (:meth:`_pages_across`).
            across = state.columns // max(1, doc.page_size[0])
            if across in doc.assembly_choices:
                doc.view = replace(doc.view, pages_across=across)
        self._place_origin(state.tile_offset, state.byte_nudge)
        self._refresh_view()  # re-clamps the position against the restored axes

    def _floored_columns(self, columns: int) -> int:
        """``columns`` as a dense stamped map would draw it - whole stamps only.

        The same floor :attr:`~celpix.core.document.Document.stamp_columns`
        applies, in the unit :meth:`_settle_tilemap_width` steps the spin by;
        every other document draws the number it is given.
        """
        doc = self._doc
        if doc is None or doc.columns_locked:
            return columns
        if doc.assembly_choices:
            return self._assembly_columns(columns)
        record = doc.record_shape[0]
        if record:
            # Whole records only, as a dense map keeps whole stamps.
            return max(1, columns // record) * record
        width, entries = doc.drawn_columns, doc.stamp_columns
        if not width or not entries:
            return columns
        unit = width // entries
        return max(1, columns // unit) * unit

    def _assembly_columns(self, columns: int) -> int:
        """``columns`` as the nearest arrangement that shows every page.

        Cols is the pages-across control on a map whose file holds pages and does
        not say how they assemble (:attr:`~celpix.core.document.Document.
        assembly_choices`), and only the divisors of the page count are
        arrangements — three across of eight pages leaves a hole. Snapped **in the
        direction the number moved**, not to the nearest: eight pages of 32 step
        128 -> 96, and 96 is as far from 64 as from 128, so nearest would hand
        back the 128 the user just stepped off and the arrow would do nothing.
        """
        doc = self._doc
        page_columns, _rows = doc.page_size
        widths = [across * page_columns for across in doc.assembly_choices]
        current = doc.drawn_columns
        if columns < current:
            return max((w for w in widths if w <= columns), default=widths[0])
        return min((w for w in widths if w >= columns), default=widths[-1])

    def _apply_view_toggle(self, field: str, on: bool) -> None:
        """Land one of the entry's view switches (commands only - gestures push).

        Show Rearranged Tiles, All Frames, Origin and Transparent 0 are one
        shape: a bool on ``doc.view`` that the project file keeps per entry.
        Writing the field is the whole of applying one - every box that shows a
        toggle is filled from the render cycle, so the refresh below is also
        what re-checks it. Every control that reaches this is disabled or hidden
        with nothing open, so there is always a document to write to.
        """
        assert self._doc is not None
        self._doc.view = replace(self._doc.view, **{field: on})
        self._refresh_view()

    def _push_view_toggle(self, field: str, text: str, on: bool) -> None:
        """Push one of the entry's view switches as an undo step.

        The gesture half of :meth:`_apply_view_toggle`, shared by every switch
        it lands (Show Rearranged Tiles, All Frames, Origin, Transparent 0), which
        differ only in which ``ViewOptions`` field they drive and what the step
        is called. One undo step each, because the project file keeps the
        setting. The guard is the ordinary one: a box re-checked to what it
        already shows is not a gesture, and one moved by an undo apply is the
        apply.
        """
        if self._applying_undo:
            return
        entry = self._workspace.current
        assert self._doc is not None and entry is not None
        before = getattr(self._doc.view, field)
        if before == on:
            return
        self._push_command(
            ViewToggleCommand(self, entry, field, text, before=before, after=on)
        )

    def _view_rows(self) -> int:
        """Tile-rows the window actually shows - the Rows setting, or the file.

        View ▸ Entire File (:meth:`MainWindow._on_entire_file_change`) lifts the
        window to every row the data fills whenever Rows would cut the file
        short, so the window draws from the file's start and the whole file is on
        screen in one piece instead of being paged through. The entry's own
        origin is held aside meanwhile (:attr:`_held_offset`). Only ever a
        *rise*: a file that already fits inside Rows is shown whole as it is,
        and shrinking the canvas to it would move the picture for no gain.

        Rows itself stays the user's own number throughout - it is the setting a
        project stores and the one the spin comes back to when the toggle goes
        off - so this, not the spin, is what every window calculation reads.
        """
        rows = self._rows.value()
        if self._doc is None or not self._entire_file.isChecked():
            return rows
        window = self._window_shape(rows)
        return max(
            rows, window.layout.rows_for(self._doc.slots_in(window, self._nudge))
        )

    def _window_shape(self, rows: int | None = None) -> WindowShape:
        """The view window the arrangement widgets describe, for paging to count
        in - ``rows`` tall, or as tall as the picture on screen."""
        return WindowShape(
            BlockLayout(
                self._columns.value(),
                self._block_cols.value(),
                self._block_rows.value(),
                self._block_order.currentData(),
            ),
            self._view_rows() if rows is None else rows,
            self._two_d.isChecked(),
        )

    def _paint_grid(
        self,
        grid,  # noqa: ANN001 - an IndexGrid or ArgbGrid
        *,
        pinned: bool,
        transparent_zero: bool = False,
    ):
        """``grid`` as a QImage, through whichever colour table its indices need.

        **The one place the table is chosen**, for every picture composed out of
        the document: the live window, a rearranged window, a tilemap, and the
        float and copy cut out of any of them. ``pinned`` says the palette row
        is already folded into the indices (pinned palette regions, or a map
        whose format gives cells a row), so the table is the palette itself and
        must not offset again; otherwise the table starts at the view's Palette
        Row (:meth:`_color_table_base`). Two copies of
        this choice are how a float comes to draw a row away from the picture
        it was lifted out of.

        The row width goes to the pinned path always: it is read only by
        ``transparent_zero``, which on that path has to clear every row's
        index 0 rather than entry 0 alone.
        """
        assert self._doc is not None
        return render_bridge.render(
            grid,
            self._doc.palette,
            self._color_table_base(pinned=pinned),
            transparent_zero=transparent_zero,
            row_stride=self._index_space() if pinned else 256,
        )

    def _color_table_base(self, *, pinned: bool) -> int:
        """The palette index :meth:`_paint_grid`'s colour table starts at.

        Split out for the one caller that needs the table as colours rather than
        as a picture: a tilemap copy's lossless payload carries the colours its
        indices were drawn through (:meth:`~...tilemap_edit.TilemapEditMixin.
        _sheet_copy`), and they have to be the ones its image beside it shows.
        """
        return 0 if pinned else self._palette_base()

    def _render_arrangement(
        self,
        pixel_bytes: bytes,
        engine,  # noqa: ANN001 - a pixel-interpret plugin
        params,  # noqa: ANN001 - the preset's engine params
        layout: BlockLayout,
        two_dimensional: bool,
        max_rows: int | None,
        biases: list[int] | None = None,
        *,
        plugin: str = "",
        transparent_zero: bool = False,
    ):
        """Decode a pixel-byte buffer through the arrangement into a rendered image.

        The shared core of the live view and the decompression overlay, so blocks
        and 2D behave identically in both: 2D reflow → decode → block layout →
        render. ``pixel_bytes`` begins at the view origin - a window of the doc's
        bytes for the live view, a decompressed scratch for the overlay.
        ``max_rows`` caps the composed height (the live view's fixed window);
        ``None`` sizes to the data (the overlay shows the whole structure). Returns
        ``(QImage, real tile count)`` - the count excludes any 2D reflow padding, so
        the canvas can background the rest.

        ``biases`` carries pinned palette regions (:meth:`_window_biases`) and is
        supplied by the **caller** rather than computed here, because only the live
        view's bytes are the ones the regions address: the overlay renders a
        decompressed scratch buffer, whose positions are not offsets into the
        entry at all. Passing it also selects the render path - with biases the
        row is already in the indices, so the color table must not offset again.

        ``plugin`` is the preset id the engine came from, which a codec failure
        names (:func:`~celpix.pipeline.render.decode_and_compose`).

        ``transparent_zero`` is the caller's for the reason ``biases`` is: only
        the live view is the entry's own picture. The decompression overlay is a
        probe of candidate bytes and the font alphabet's sheet a reference of
        every glyph, and both stay opaque, so no pixel of either is hidden.
        """
        assert self._doc is not None
        grid, filled = pipeline.decode_and_compose(
            pixel_bytes,
            engine,
            params,
            layout,
            two_dimensional,
            max_rows,
            biases,
            plugin=plugin,
        )
        return (
            self._paint_grid(
                grid, pinned=biases is not None, transparent_zero=transparent_zero
            ),
            filled,
        )

    def _window_palette_rows(self, cols: int, rows: int) -> list[int | None] | None:
        """The **pinned** row of each visible slot, ``None`` where none is pinned.

        The whole of what pinned palette regions cost at render time. Each slot is
        resolved to the pixel its tile starts at, that pixel is looked up in the
        regions, and the row it finds is taken through the entry's palette row
        base — a pinned row is a *named* row, so the number that comes back is a
        row of the palette on screen and not of the file's own numbering.

        A slot in no region answers ``None`` rather than the view's own palette row
        row, because the two callers want different things from it and only one of
        them can substitute. :meth:`_window_biases` puts the view's row back, since
        the picture has to be drawn through *something*; the row **labels** must not,
        or every unpinned tile in the window is numbered with the view's row — which
        is what the overlay is meant to distinguish the pinned few from
        (:meth:`~celpix.ui.canvas.Canvas.set_palette_rows`). Reading the label
        off the recolour hid that for as long as Palette Row was 0, where the two agree.

        Returning **None for the whole list** on an unpinned document is
        load-bearing, and a different statement from the per-slot one: it is what
        keeps every existing view on the original single table path, allocating
        nothing and shifting nothing.

        Addressing follows the walk in force rather than assuming tiles are
        contiguous, so this is correct under the 2D wide-bitmap reading too - there
        the pixel space is the bitmap's own and
        :func:`~celpix.core.arrangement.tile_first_pixel` returns the tile's
        top-left. A rearrangement is resolved first, so a pinned tile keeps its row
        when it is dragged somewhere else: the region names where the tile *lives*,
        and a rearrangement moves display positions, not tiles.
        """
        assert self._doc is not None
        regions = self._active_palette_regions()
        if regions.is_empty():
            return None
        doc = self._doc
        view = doc.view
        per_tile = doc.tile_width * doc.tile_height
        tile_rearrangement = self._active_tile_rearrangement()
        count = cols * rows
        if tile_rearrangement.is_identity():
            # The ordinary case: the window is one contiguous run of slots, so the
            # walk's own addressing gives each one's first pixel directly.
            origin = self._offset * per_tile  # the render origin, not the record
            offsets = [
                origin
                + tile_first_pixel(
                    slot,
                    doc.tile_width,
                    doc.tile_height,
                    cols,
                    view.two_dimensional,
                )
                for slot in range(count)
            ]
        else:
            # Rearranged (1D only - the tool is off under 2D), so each slot shows
            # whichever tile the rearrangement sends it, not the one it sits on.
            offsets = [
                actual * per_tile
                for actual in tile_rearrangement.actual_run(self._offset, count)
            ]
        return [
            None if row is None else self._drawn_palette_row(row)
            for row in regions.rows_for(offsets, None)
        ]

    def _window_biases(self, cols: int, rows: int) -> list[int] | None:
        """The rows above as index shifts — what the composer actually applies.

        Split from :meth:`_window_palette_rows` so the number drawn on a tile and
        the palette it is drawn through come from one computation: a label that
        could disagree with the recolour would be worse than no label.

        This is the end that fills the unpinned slots in, with the view's own row —
        every tile has to be drawn through some row, and an unpinned one is drawn
        through exactly the row it would be without any of this. The view's row is
        the one row here that does *not* go through the base: it is a row picked
        in the palette that is loaded, so it is already absolute
        (:attr:`~celpix.core.document.Document.palette_row_base`).
        """
        per_row = self._window_palette_rows(cols, rows)
        if per_row is None:
            return None
        space = self._index_space()
        view_row = self._doc.view.palette_row if self._doc is not None else 0
        return [(view_row if row is None else row) * space for row in per_row]

    def _tilemap_columns(self) -> int:
        """How many cells across the map is drawn — the Cols setting, clamped.

        The setting, not the format's own width: the width is put *into* Cols
        when the entry loads (:meth:`_apply_tilemap_columns`), so what is on
        screen is what the spin says and changing it works. Only bounded below,
        at 1, and above by the cell count — a width past the map is the same
        picture with empty space beside it, worth avoiding but not refusing.

        A document that **fixes** its own width is the exception, and the same one
        the renderer makes: an assembly's pages and a dense map's stamps both cut
        the row at a place the file decided, so the number comes from the document
        rather than the spin
        (:attr:`~celpix.core.document.Document.drawn_columns`). Asking the same
        authority is what keeps the selection reading the canvas off the grid the
        picture was actually placed on, instead of relying on a sync pass having
        already pushed that number into the spin.
        """
        assert self._doc is not None and self._doc.cells is not None
        # The **drawn** positions, not the file's cells: a fontmap spells a
        # dictionary code out into the characters it stands for, and each of them
        # takes a position of its own
        # (:attr:`~celpix.core.document.Document.drawn_positions`).
        count = self._doc.drawn_positions
        columns = self._doc.drawn_columns or self._columns.value()
        return max(1, min(columns, count or 1))

    def _sprite_sheet(self):  # noqa: ANN201 - a pipeline.SpriteSheet
        """The frame layout of the sprite object on screen, or None for anything else.

        The single answer the render and the selection both take their grid from
        (:class:`~celpix.pipeline.pipeline.SpriteSheet`): a sprite object has no
        cells on the canvas, so what is placed and what is selected is the plain
        tile, and both sides have to count them the same way.
        """
        doc = self._doc
        if doc is None or not doc.is_sprite:
            return None
        return pipeline.sprite_sheet(doc, self._tilemap_columns())

    def _apply_tilemap_columns(self, entry, *, restored: bool) -> None:  # noqa: ANN001
        """Set Cols to the width ``entry``'s format states, if it states one.

        A screen and a PNL panel are 32 cells across and a stamp layout 128; the file
        knows, and a wrong guess **shears** the picture into diagonal stripes
        rather than failing, which is the worst way to be wrong. Applied on load
        only, and skipped when a project ``restored`` a width of its own, so it is
        a starting point rather than something that fights the spin.

        Whether there *was* one is the caller's to say, not something to read off
        the entry here: the restore has already run by this point and consumed the
        pending view it would have been read from
        (:meth:`~...session.SessionMixin._apply_restored_state`).

        The width lands on the **document's view**; the Cols spin is only touched
        where ``entry`` is the one on screen. This runs for every tilemap load,
        and most loads are not that entry's: a bound source resolved on demand
        inside another map's read, a first activation (loaded before ``current``
        moves — writing the spin there would be captured back onto the *outgoing*
        entry's view), an off-screen re-read. Their width written to the widget
        becomes the shown entry's the next time the view is rebuilt from it —
        which is how rebinding a stamp layout to a not-yet-loaded panel used to
        halve the layout's own columns, irrecoverably, since the carried-over
        view then reads as the width it "was seen at". The entry on screen gets
        the spin seeded either here (a reload in place) or by
        :meth:`~...session.SessionMixin._restore_session` reading the view this
        wrote (an activation).
        """
        width = self._tilemap_columns_hint(entry)
        if width and not restored:
            doc = entry.doc
            # A file that fixes its own width states it in its own unit — one
            # page, one row of stamps — and the document is where that is turned
            # into the width the picture is laid out at, so this seeds Cols with
            # the same number the layout is about to use rather than that unit.
            if doc is not None and doc.drawn_columns:
                width = doc.drawn_columns
            if doc is not None:
                doc.view.columns = width
            if entry is self._workspace.current:
                with signals_blocked(self._columns):
                    self._columns.setValue(width)

    def _settle_tilemap_width(self) -> None:
        """Let a tilemap that fixes its own width own Cols while it applies.

        The tilemap counterpart of
        :meth:`~...arrangement.ArrangementMixin._settle_bitmap_width_and_columns`, and
        it runs after that one for the same reason it exists: both take the column
        count over, and the last word has to be one of them. A tilemap wins
        wherever its width is not a preference at all
        (:attr:`~celpix.core.document.Document.columns_locked`) — pages are cut at
        a fixed size and a *stated* stamp width is the file's, so any column count
        but the one the file implies breaks the row at the wrong place and shears
        the picture into diagonal stripes
        (``docs/design/tilemap-entry.md`` §3.1, §6).

        **A dense map whose format states no width is the other way round.** Its
        entries are a plain rectangle with one per stamp, so the width is the same
        preference an ordinary tilemap's is, and nothing but Cols can supply it —
        a slice lifted out of a disk image runs no container, and its header is
        four bytes before where the entry starts. There the document resolves its
        width *through* ``view.columns``, so the spin's value has to be on the
        view before this reads ``drawn_columns`` back. **The caller puts it
        there**, immediately above the call (:meth:`_refresh_view`), because that
        write leaves the view hybrid — one field ahead of the rest — until the
        whole of ``ViewOptions`` is rebuilt a dozen lines later, and a lifetime
        that short belongs where both ends of it are visible. Nothing here writes
        to the document, so this pass is as safe to call twice, or from somewhere
        else, as its bitmap sibling.

        What comes back on such a map is the spin's value floored to whole stamps:
        setting Cols to 47 on a 2x2 map draws 46, because a row that ends halfway
        through a stamp puts the other half at the start of the next.

        **Cols is the assembly control, and only where there is one to make.** A
        format that states its layout — a screen file's four quadrants are one
        64x64 tilemap and the editor's own loader says which corner each goes in
        (:attr:`~celpix.core.document.Document.stated_pages_across`) — leaves
        nothing to pick, and a picker there would be inviting the user to shear a
        picture whose shape is not in question: the spin mirrors the width and is
        locked. A format that holds pages and says nothing about how they sit is
        the other case (:attr:`~celpix.core.document.Document.assembly_choices`).
        The default there is a guess, so Cols stays live, moves a page at a time
        and snaps to the arrangements that show every page
        (:meth:`_assembly_columns`). No second widget, because an assembly *is* a
        width: "two pages across" and "64 cells across" are one statement, and a
        separate box would be a second place to say it that the first could
        disagree with.
        """
        doc = self._doc
        width = doc.drawn_columns if doc is not None else 0
        # The unit Cols moves in, which is the unit it is *read* in: a step of one
        # on a map that floors to whole stamps would land back where it started.
        # Taken as the ratio the document itself lays out at rather than off the
        # chain, so it is the number that actually did the flooring however the
        # width was arrived at (:attr:`~...Document.stamp_columns`).
        entries = doc.stamp_columns if doc is not None else 0
        if doc is not None and doc.assembly_choices:
            # A page at a time: the arrangements are whole pages across, and the
            # gesture snaps on to the ones that show every page
            # (:meth:`_assembly_columns`).
            self._columns.setSingleStep(doc.page_size[0])
        elif doc is not None and doc.record_shape[0]:
            self._columns.setSingleStep(doc.record_shape[0])
        else:
            self._columns.setSingleStep(width // entries if width and entries else 1)
        if not width:
            # Nothing here fixes a width: an ordinary tilemap, a sprite object, or
            # no document at all — `drawn_columns` is 0 for each. Cols is left
            # exactly as the bitmap-width pass set it, since taking it over is the
            # only thing this pass does to it and there is nothing to hand back
            # that the earlier owner has not already decided.
            self._label_columns(locked=False)
            return
        # A width means there is a document: the read above is what produced it.
        locked = doc.columns_locked
        if locked:
            self._columns.setEnabled(False)
        self._label_columns(locked=locked)
        # The spin **mirrors** the width rather than setting it: the layout and the
        # selection both take it from the document, so this is what puts the number
        # where the user can read it (and where a project stores it). Unlocked, that
        # is also what shows the user the flooring — the typed 47 reads back as 46.
        if self._columns.value() != width:
            with signals_blocked(self._columns):
                self._columns.setValue(width)

    def _label_columns(self, *, locked: bool) -> None:
        """Say what Cols counts, or what has taken it over — caption included.

        Three readings, because a column is a different thing in each: a tile on
        a pixel document, a **cell** on a tilemap — which may be a metatile of
        several tiles — and a whole **frame** on a sprite object, whose Cols lays
        out the strip the canvas shows rather than anything inside a frame. One
        wording over all three is wrong on two of them, and wrong in the way a
        user cannot check: the number does not say what it counts.

        The caption is half the control's hover target
        (:func:`~celpix.ui.widgets.add_labelled`), so a live-looking label over a
        dead input is exactly where "why can't I type here" lands.
        """
        doc = self._doc
        if locked:
            # Only a grid map gets here — a sprite object neither pages nor stamps
            # — so the locked wording speaks cells and needs no reading of its own.
            # Which of the three took it over does have to be said, though: the
            # user is being told why the spin is dead, and "pages" on a map that
            # has none sends them looking for something that is not there. In the
            # order :attr:`~...Document.drawn_columns` resolves them, since a
            # paged nametable is locked by two things at once and the assembly is
            # the one that decided the number.
            if doc is not None and doc.pages and not doc.assembly_choices:
                tip = COLS_ASSEMBLED_TIP
            elif doc is not None and doc.row_plane_columns:
                tip = COLS_ROW_PLANE_TIP
            else:
                tip = COLS_STAMPED_TIP
        elif doc is None or not doc.is_tilemap:
            tip = COLS_TIP
        elif doc.is_sprite:
            tip = COLS_FRAMES_TIP
        elif doc.assembly_choices:
            tip = COLS_PAGES_TIP
        else:
            # A live spin on a map that still stamps: the number is the user's,
            # and it is theirs in whole stamps (:meth:`_settle_tilemap_width`).
            if doc.record_shape[0]:
                tip = COLS_RECORDS_TIP
            else:
                tip = COLS_STAMPS_TIP if doc.drawn_columns else COLS_CELLS_TIP
        self._columns.setToolTip(tip)
        self._columns_label.setToolTip(tip)
        self._columns_label.setEnabled(self._columns.isEnabled())

    def _pages_across(self) -> int:
        """The assembly to store for this entry, or 0 where there is none to store.

        0 rather than 1 for an unpaged document, because the two say different
        things: 1 is "laid out in a column, having been asked", and 0 is "never
        asked". Only the first is worth keeping in a project — and a format that
        **states** its assembly was never asked either, so it stores 0 too rather
        than a copy of a fact the container republishes on every read.

        Otherwise a passthrough of what the document already holds, which is a
        project's own value or the one a Cols gesture put there
        (:meth:`_apply_view_axes`). 0 survives as "never asked": a map nobody has
        moved Cols on keeps opening on the default arrangement, so a better
        default later is not pinned out by a number no one chose.
        """
        doc = self._doc
        if doc is None or not doc.pages or doc.stated_pages_across:
            return 0
        return doc.view.pages_across

    def _render_tilemap(self):
        """Render a tilemap document — a grid of cells, or a sprite object's
        frames laid out one after another.

        Both shapes live in :func:`~celpix.pipeline.pipeline.tilemap_image`, and
        this is only the Qt end of it: the same function is what PNG export
        renders through, so an exported map is the picture on screen rather than
        a second rendering that could drift from it.

        A tilemap is **always drawn entire**. Its extent is the file's, not a
        window into a large bank, and paging a screen would hide the thing being
        read (``docs/design/tilemap-entry.md`` §8). Which colour table it is
        drawn through is :meth:`_tilemap_grid_image`'s choice.
        """
        assert self._doc is not None
        drawn = pipeline.tilemap_image(
            self._doc, self._registry, self._tilemap_columns()
        )
        # The composed grid travels with the image because a **float** needs the
        # same one to punch its hole into, and composing a map is the expensive
        # half of a repaint — it is the whole file, not a view window, so asking
        # for it twice doubles the cost of every repaint made while pixels are in
        # the air. The two branches beside this one compose only their window,
        # and hand back None rather than pretending otherwise.
        return (
            self._tilemap_grid_image(drawn.grid, drawn.hidden),
            drawn.drawn,
            drawn.grid,
        )

    def _tilemap_grid_image(self, grid, hidden=()):
        """A composed tilemap grid as a QImage, under this document's colour rule.

        ``hidden`` is the undrawn positions to paint the background over
        (:func:`~celpix.ui.render_bridge.paint_hidden`). It defaults to none for
        the **live preview**, which composes a window of the map mid-stroke and
        has no business blanking positions the stroke is not touching.

        Two colour-table paths, decided by whether the **format** gives a cell a
        palette row (:attr:`~celpix.core.document.Document.folds_palette_rows`).
        Where it does the row is already folded into the indices upstream and the
        table must not offset again — the pinned-region path, and the one every
        hardware map takes, including one whose cells all sit on row 0: those
        zeros are the file's answer and stand until something edits them. Where
        the format has no such field (a Game Boy map's bare tile number, a
        converted screen's low byte) nothing has answered, and the map indexes one
        block of the palette exactly as a pixel document does — Palette Row picks which.

        Split out because the **live preview** of a stroke has to pick the same
        way (:meth:`~...pixel_edit.PixelEditMixin._render_preview`): a preview
        drawn through the other table would jump a row the moment the mouse went
        down and jump back on release. Two copies of this choice drifted on two
        arguments within a day of existing.
        """
        assert self._doc is not None
        image = self._paint_grid(
            grid,
            pinned=self._doc.folds_palette_rows,
            transparent_zero=self._doc.view.transparent_zero,
        )
        return render_bridge.paint_hidden(image, hidden)

    def _tile_id_labels(self) -> list[int | None] | None:
        """The tile each visible cell names, by canvas slot — or None for no labels.

        The one question a tilemap view cannot otherwise answer: a cell *names* a
        tile that lives in another entry, and which one is not recoverable by
        looking at the picture. Off unless asked for, since a number over every
        cell is a lot of ink for something you want in bursts.

        Indexed by **tile** slot, not by cell, because that is the space the
        canvas places in — a cell covering a 2x2 metatile occupies four slots, and
        only its first carries the number so the label is drawn once per cell.

        The number is the cell's own index **as the file stores it**, before the
        binding's base tile: that is what a hex editor shows at those bytes, what
        the Base tile spin is expressed in, and what stays put when the base
        moves. A stamp layout labels the tiles it resolves *to*, because those are
        the cells being drawn (``Document.drawn_cells``).

        A sprite object gets none. Its subsprites sit at signed pixel offsets rather
        than in slots, so there is no cell for a number to belong to.
        """
        doc = self._doc
        if doc is None or not doc.is_tilemap or not self._show_tile_ids:
            return None
        if doc.is_sprite:
            return None
        return self._per_cell_slots(lambda cell: cell.index)

    def _per_cell_slots(self, value_of: Callable[[Cell], _T | None]) -> list[_T | None]:
        """``value_of`` each cell, by canvas **tile** slot, once per cell.

        The shape every per-cell overlay hands the canvas (the tile IDs, the
        attribute badges, the palette-row numbers): indexed by tile slot because
        that is the space the canvas places in, so a cell covering a 2x2 metatile
        carries its value on its first slot and None on the other three, and the
        label is drawn once per cell. Walked in the order the cells are *drawn*
        (``Document.laid_out_cells``): an assembled screen file draws its pages
        side by side, so values taken in file order would land on the wrong half
        of the picture.
        """
        assert self._doc is not None
        pad = [None] * (self._doc.tiles_per_cell - 1)
        slots: list[_T | None] = []
        for cell in self._doc.laid_out_cells:
            slots.append(value_of(cell))
            slots.extend(pad)
        return slots

    def _cell_attr_marks(self) -> list[int | None] | None:
        """The attribute badges for each visible cell, by canvas slot — or None.

        :meth:`_tile_id_labels`' badge twin, for the two per-cell fields no
        render can show: **priority** is carried and never drawn (celPix has no
        layers), and **flags** are bits the format has that celPix does not
        interpret. Without a readout, editing either through the property row
        is blind — the change lands and the picture looks exactly the same.

        Marked only for the fields the *format* declares
        (:meth:`~...tilemap_edit.TilemapEditMixin._cell_fields`), so a badge
        can never claim a bit the file has nowhere to store; same shape rules
        as the labels — by tile slot, once per cell, in drawn order — and the
        **drawn** cells, so a chained map badges what is actually on screen.
        """
        doc = self._doc
        if doc is None or not doc.is_tilemap or not self._show_cell_attrs:
            return None
        if doc.is_sprite:
            return None
        fields = self._cell_fields()
        priority = "priority" in fields
        flags = "flags" in fields
        if not priority and not flags:
            return None

        def mark(cell: Cell) -> int | None:
            mask = 0
            if priority and cell.priority:
                mask |= ATTR_PRIORITY_BIT
            if flags and cell.flags:
                mask |= ATTR_FLAGS_BIT
            return mask or None

        return self._per_cell_slots(mark)

    def _line_end_slots(self) -> frozenset[int]:
        """The canvas slots whose cell ends a line — a **fontmap** only.

        The one thing a text run's picture cannot say for itself. A grid of glyph
        tiles is a correct drawing of the cells and shows nothing of where the
        strings stop, which on most formats is not even where the row does: a
        level-name region breaks mid-row, over and over, and the canvas draws it
        as one unbroken block of letters.

        Which cells those are is :meth:`~celpix.core.font.FontAlphabet.ends_line`'s
        answer and not this method's, so the mark on the picture and the newline
        in the text window come out of one rule. Where **no alphabet** is picked
        the terminator bit is still a fact about the cells and still worth
        drawing — it is read off the format, not off the font, and it is the only
        thing legible about a stream nothing has explained yet.

        Empty for everything that is not a fontmap, and indexed by the slot each
        cell **starts** at, like :meth:`_tile_id_labels`' numbers.
        """
        doc = self._doc
        if doc is None or not doc.is_fontmap:
            return frozenset()
        alphabet = doc.font_alphabet
        per_cell = doc.tiles_per_cell
        return frozenset(
            at * per_cell
            for at, cell in enumerate(doc.laid_out_cells)
            if (
                alphabet.ends_line(cell.index, cell.ends_line)
                if alphabet is not None
                else cell.ends_line
            )
        )

    def _palette_row_labels(self, cols: int, rows: int) -> list[int | None] | None:
        """The row to number each canvas slot with — the overlay, for both stores.

        One switch over two answers, because it is one question: which slots name
        a palette row of their own, and which row. A pixel document's named
        rows are its pinned regions (:meth:`_window_palette_rows`); a tilemap's
        are its cells (:meth:`_cell_palette_rows`). Both come back as rows of the
        palette on screen, taken through the base, so the number over a tile and
        the ring in the palette grid are the same number
        (:meth:`~...palette_regions.PaletteRegionsMixin._drawn_palette_row`).
        """
        if not self._show_palette_rows:
            return None
        doc = self._doc
        if doc is not None and doc.is_tilemap:
            return self._cell_palette_rows()
        return self._window_palette_rows(cols, rows)

    def _cell_palette_rows(self) -> list[int | None] | None:
        """The row each visible cell draws through, by canvas slot — or None.

        :meth:`_tile_id_labels`' twin, and the same shape for the same reasons:
        indexed by **tile** slot because that is the space the canvas places in,
        one number per cell so a metatile is labelled once, and walked in the
        order the cells are *drawn* so an assembled screen numbers the half of
        the picture it is looking at.

        The **drawn** cells, so a chained map shows the rows its stamps actually
        carry rather than the zeros its own coordinate words hold
        (:meth:`~celpix.core.document.Document.resolve`).

        None where the format gives a cell no row — there the whole map is read
        under Palette Row and a number over every cell would repeat one control — and
        None for a sprite object, whose subsprites sit at pixel offsets rather
        than in slots.
        """
        doc = self._doc
        if doc is None or doc.is_sprite or not doc.cells_carry_palette_rows:
            return None
        return self._per_cell_slots(
            lambda cell: self._drawn_palette_row(cell.palette_row)
        )

    def _sync_palette_row(self) -> None:
        """Say what Palette Row means here — the view's row, or the row being picked.

        A cell that has a palette row to name is the format's word on which
        colours the map is read in, whatever this file's cells set it to: a
        view-wide row on top would shift a map that is already in the colours it
        was authored in, and the way to change one is to edit the cells. Where
        the format has no such field nothing has answered, and the picture still
        has to be read under *some* row — so the spin is that row, as it is on a
        pixel document.

        Live either way, and the tooltip is the whole of the difference. What the
        spin is on such a map is the row being *pointed at* — the block the
        palette grid outlines, the row the tile sheet is read in, and the row Set
        Selection's Palette Row writes into the cells
        (:meth:`~...tilemap_edit.TilemapEditMixin._assign_cell_palette_row`). Only
        the render ignores it, and greying the input would refuse the one gesture
        that needs it in order to say so.

        Not in the capability table because it is the *format* that decides, not
        the content kind — two tilemaps can answer differently.
        """
        assert self._doc is not None
        # A direct-colour format stores colours rather than indices, so there
        # is no row for anything to draw through or be assigned: greyed, not
        # hidden, so the bar keeps its shape as the pixel format changes.
        direct = self._is_direct_color()
        view_row = not (self._doc.is_tilemap and self._doc.cells_carry_palette_rows)
        if direct:
            tip = PALETTE_ROW_DIRECT_TIP
        else:
            tip = PALETTE_ROW_TIP if view_row else PALETTE_ROW_CELLS_TIP
        for widget in (self._palette_row, self._palette_row_label):
            widget.setToolTip(tip)
            widget.setEnabled(not direct)

    def _render_rearranged(self, layout: BlockLayout, rows: int):
        """Render the window when a rearrangement is in force.

        The byte path above cannot serve this: a rearranged window's tiles are
        gathered from wherever it sends them, not from one contiguous slice. So
        the tiles come through ``_decode_run`` — the same choke point that
        resolves it for every edit, which is what keeps what is drawn and
        what is written in agreement — and only the layout is shared.

        A window running past the end of the file is short by the same count it
        always was: a rearrangement permutes existing tiles, so the positions with
        nothing behind them are exactly the ones past the last tile.
        """
        assert self._doc is not None
        window_tiles = layout.columns * rows
        tiles = self._decode_run(self._offset, window_tiles, report=False) or []
        biases = self._window_biases(layout.columns, rows)
        grid = pipeline.compose_tiles(tiles, layout, rows, biases)
        return (
            self._paint_grid(
                grid,
                pinned=biases is not None,
                transparent_zero=self._doc.view.transparent_zero,
            ),
            len(tiles),
        )

    def _render_window(self, layout: BlockLayout, cols: int, rows: int):
        """The window's picture by whichever route the document takes.

        Returns ``(image, filled, composed)`` - ``composed`` is the tilemap
        route's grid, None on the other two.

        **The refresh's failure boundary**, by way of :meth:`_quiet_render`: a
        codec that raises here draws the window blank and lets the rest of
        :meth:`_refresh_view` run, because its callers swap state around it (an
        entry switch, an applied edit) and a refresh that aborts half-way leaves
        ``_doc`` and the canvas showing different documents.
        """
        assert self._doc is not None
        view = self._doc.view

        def render():  # noqa: ANN202 — the same tuple as the method's
            if self._doc.is_tilemap:
                # A third route beside the two byte/tile ones: the cells are the
                # document, and the tiles come from wherever it is bound.
                # Placement is still the shared composer — see _render_tilemap.
                return self._render_tilemap()
            if self._active_tile_rearrangement().is_identity():
                engine, preset = self._registry.engine_for(
                    self._doc.pixel_config.interpret_preset_id
                )
                # From the render origin, which Entire File can hold apart from
                # the one ``view`` records (see the clamps in _refresh_view).
                window = self._doc.window_bytes(
                    self._offset, cols * rows, view.byte_nudge
                )
                image, filled = self._render_arrangement(
                    window,
                    engine,
                    pipeline.tile_params(self._doc, engine, preset.params),
                    layout,
                    view.two_dimensional,
                    max_rows=rows,
                    biases=self._window_biases(cols, rows),
                    plugin=preset.id,
                    transparent_zero=view.transparent_zero,
                )
                # The window arrives padded to whole tiles, which the 1D count
                # shrugs off and the 2D one does not: padding a short last
                # bitmap-row reaches slots the data never did. The document's
                # own count is of the unpadded bytes.
                filled = min(filled, max(0, self._doc.tile_count - self._offset))
                return image, filled, None
            return (*self._render_rearranged(layout, rows), None)

        result = self._quiet_render(render)
        if result is None:
            blank = pipeline.compose_tiles([], layout, rows)
            image = self._paint_grid(
                blank, pinned=False, transparent_zero=view.transparent_zero
            )
            return image, 0, None
        return result

    def _quiet_render(self, render: Callable[[], _T]) -> _T | None:
        """``render()``, or None when its codec raised — reported at most once.

        The failure boundary every picture of the current document is drawn
        inside: the canvas (:meth:`_render_window`), and the tool windows the
        refresh tail redraws from the same tiles — the tile source dock, the
        font alphabet's sheet, the subsprite sheet. A codec that raises - a
        plugin bug, a geometry it rejects - arrives as a :class:`PipelineError`
        and stops here; the caller draws its picture blank on None and carries
        on, so the refresh it is part of completes.

        The dialog follows :attr:`_render_failure`: a message already told for
        this entry under this reading stays quiet, so a failure that persists
        across repaints is reported once, and the second picture of the same
        tiles failing the same way adds nothing. A render that succeeds on
        another entry, or under another reading of this one - the user picked
        a different format, which worked - forgets what was told, so picking the
        failing one again is news.
        """
        current = self._workspace.current
        reading = self._render_reading()
        seen = self._render_failure
        seen_entry = seen[0]() if seen is not None and seen[0] is not None else None
        same = seen is not None and seen_entry is current and seen[1] == reading
        try:
            result = render()
        except PipelineError as exc:
            summary = exc.summary()
            if same and summary in seen[2]:
                return None
            # Marked before the dialog opens: its event loop can repaint, and
            # that repaint has to find the failure already told.
            if same:
                seen[2].add(summary)
            else:
                ref = weakref.ref(current) if current is not None else None
                self._render_failure = (ref, reading, {summary})
            self._report(exc)
            return None
        if seen is not None and not same:
            self._render_failure = None
        return result

    def _render_reading(self) -> tuple:
        """What the current document's tiles are decoded under - the formats and
        the tile geometry - as one comparable value.

        What a render failure is remembered against beside the entry
        (:meth:`_quiet_render`): the same entry read another way is a different
        render, and a failure under it is the user's new question, not a repeat.
        Scrolling, zooming and painting leave it alone.
        """
        doc = self._doc
        if doc is None:
            return ()
        tilemap = doc.tilemap_config
        return (
            doc.pixel_config.interpret_preset_id,
            dict(doc.pixel_config.interpret_params),
            doc.tile_width,
            doc.tile_height,
            tilemap.interpret_preset_id if tilemap is not None else None,
        )

    def _refresh_view(self) -> None:
        assert self._doc is not None
        # A bitmap width owns the column count (it *is* the width, in tiles), so
        # settle Cols - and whether the width applies at all - before anything
        # reads them.
        self._settle_bitmap_width_and_columns()
        # A dense stamped map with no stated width resolves its own width *from*
        # the view, so the spin's value goes there before the pass below reads it
        # back (:attr:`~celpix.core.document.Document.stamp_columns`). This is the
        # one field that runs ahead of the rest of `ViewOptions`, and the rebuild
        # that brings the rest into step is the assignment at the end of this
        # method — the whole lifetime of the hybrid, in one place.
        if self._doc.is_tilemap and not self._doc.columns_locked:
            self._doc.view.columns = self._columns.value()
        # And a paged tilemap's assembly owns Cols in turn, so it settles after
        # the bitmap pass: two passes can claim it and only the second can have
        # the last word (see :meth:`_settle_tilemap_width`).
        self._settle_tilemap_width()
        cols = self._columns.value()
        # Rows is a free display-window height (bounded only by the spin's own 256
        # cap), not by the data. Asking for more rows than the file fills just
        # leaves the neutral background showing past the last tile row (see
        # shown_rows below) instead of clamping the input - so the height survives
        # switching to a format whose larger tiles leave far fewer rows of data.
        # Re-clamp the offset next: a smaller file, or a bigger window (cols/rows),
        # can push the previous offset past the last page.
        rows = self._view_rows()  # the height on screen; Rows, or the whole file
        # Two clamps, which agree unless View > Entire File lifted the window: the
        # origin the entry records is clamped against Rows - the window a save and
        # an entry switch come back to - and only the *render* starts wherever the
        # lifted window clamps it (the file's start). Writing that back would move
        # the saved position for a mere way of looking, and dirty the project.
        recorded = self._doc.clamp_tile_offset(
            self._recorded_offset(), self._window_shape(self._rows.value()), self._nudge
        )
        self._offset = self._doc.clamp_tile_offset(
            recorded, self._window_shape(rows), self._nudge
        )
        self._held_offset = recorded if recorded != self._offset else None
        self._clamp_palette_row(self._doc.palette)
        # A replace rather than a fresh ViewOptions: the entry's own answers
        # that no widget holds (Show Rearranged Tiles, All Frames, the frame
        # box, Origin, Transparent 0, the tile rearrangement, the pinned palette
        # regions) are written to doc.view directly by their gestures and undo
        # (:meth:`_apply_view_toggle`, ``_apply_frame``,
        # ``_set_tile_rearrangement``, ``_set_palette_regions``), so they carry
        # through as they stand, and everything named here comes off the widgets
        # and the window's app-wide preferences.
        self._doc.view = replace(
            self._doc.view,
            columns=cols,
            # The *setting*, not the height above: under View ▸ Entire File the
            # two differ, and it is the setting a project stores and an entry
            # switch restores - saving a file-sized row count would overwrite it.
            rows=self._rows.value(),
            zoom=self._zoom.value(),
            palette_row=self._palette_row.value(),
            tile_offset=recorded,
            byte_nudge=self._nudge,
            block_columns=self._block_cols.value(),
            block_rows=self._block_rows.value(),
            block_order=self._block_order.currentData(),
            two_dimensional=self._two_d.isChecked(),
            bitmap_width=self._bitmap_width.value(),
            show_palette_regions=self._show_palette_regions,
            # Like the toggle above it: a local preference the model reads here
            # rather than a per-entry choice, so the render and the export take
            # one bundle and cannot disagree about how the base ends.
            wrap_palette_rows=self._wrap_palette_rows,
            # Off the picker, which the settle pass above has just brought into
            # step with the document — so this stores the assembly in force and
            # not a value one refresh behind it. 0 on everything unpaged, which is
            # what keeps the field out of an ordinary project file.
            pages_across=self._pages_across(),
        )
        # Straight after the view is written and before anything composes from
        # it: on a **font sheet** Cols and the Pattern are what say how big one
        # glyph is, so moving either changes what every string bound to this
        # sheet draws and not only this picture
        # (:meth:`~...session.SessionMixin._resync_glyph_layouts`). A scan of the
        # open entries on any other kind of document, and nothing else.
        current = self._workspace.current
        if current is not None:
            self._resync_glyph_layouts(current)
            # Cols again, for a table other maps stamp from at the width it is
            # viewed at (:meth:`~...bindings.BindingsMixin._resync_chain_widths`).
            self._resync_chain_widths(current)
        # Deferred decode: only the visible window's bytes are sliced, then decoded
        # and laid out by the shared arrangement path (2D reflow / block layout).
        # Reads back through doc.view (like zoom/grid below) so the freshly stored
        # ViewOptions is genuinely the render input, not a dead mirror.
        view = self._doc.view
        layout = BlockLayout(
            cols, view.block_columns, view.block_rows, view.block_order
        )
        # Everything the pins are resolved from has just been settled above.
        self._bias_map_cache = None
        image, filled, composed = self._render_window(layout, cols, rows)
        tw, th = self._pixel_tile_size()
        self._canvas.set_tile_size(tw, th)
        self._canvas.set_zoom(view.zoom)
        # Off the workspace, not the view: the grid is one project-wide setting
        # (see MainWindow._on_grid_change), so it survives switching entries.
        self._canvas.set_grid(*self._grid_settings())
        # On a tilemap the block *is* the cell, so the grid's coarse level lands
        # on cell boundaries — which is the structure being read there, where the
        # arrangement axes belong to the pixel view and stay at 1x1. On a **sprite
        # object** the block is the *frame*: it has no cells on screen, and the
        # frame is what its tiles group into — which is also what lets the slots
        # past the last frame be backgrounded as the space they are (see the
        # ``filled`` above and :attr:`~...pipeline.SpriteSheet.slots`).
        sheet = self._sprite_sheet()
        if sheet is not None:
            block = (*sheet.frame, "row")
        elif self._doc.is_tilemap:
            block = (*self._doc.cell_tiles, "row")
        else:
            block = (view.block_columns, view.block_rows, view.block_order)
        self._canvas.set_arrangement(*block)
        # The stamp gestures place in a different unit from the block exactly on
        # a stamped chain — a press lays a whole stamp while the block stays one
        # cell — and the canvas has to be told, so the pick rectangle, the
        # click-vs-drag test and the hover preview anchor all snap to what a
        # press actually places. (0, 0) leaves the block deciding, which is
        # right everywhere stamping is not offered.
        if self._doc.is_tilemap and not self._doc.is_sprite:
            self._canvas.set_stamp_unit(*self._doc.stamp_tiles)
        else:
            self._canvas.set_stamp_unit(0, 0)
        # And on a sprite map no slot names a piece at all, so the stamp's
        # gestures report pixels there (``sprite-map.md`` §10.1).
        self._canvas.set_stamp_in_pixels(self._doc.is_sprite)
        self._canvas.set_filled_tiles(filled)
        # The labels are their own switch: a row can be shown without the
        # recolour and either without the other (`palette_regions.py`). One
        # switch, two stores - a pixel document's pins, a tilemap's cells.
        self._canvas.set_palette_rows(self._palette_row_labels(cols, rows))
        # The tilemap-side annotation, and the same kind of thing: a number laid
        # over the art saying what the picture cannot.
        self._canvas.set_tile_ids(self._tile_id_labels())
        # Its badge twin, for the two fields no render can show: priority and
        # the format's uninterpreted flags.
        self._canvas.set_cell_attrs(self._cell_attr_marks())
        # And the fontmap's, which has no switch because it is not an annotation:
        # where a string stops is content, and the grid of glyphs shows none of it.
        self._canvas.set_line_ends(self._line_end_slots())
        self._canvas.set_image(image)
        # A lifted float's source is shown blank, never written, so a fresh base
        # image has to have that hole punched back into it — over the grid this
        # render just composed, where there is one, rather than a second copy of it.
        self._refresh_float_preview(composed)
        # And the floating pixels themselves, for the other half of the same rule:
        # the overlay carries its own rendered image, so anything that recolours
        # the base — a palette edit, a Palette Row move, the Transparent 0 box — leaves
        # a float in the air showing the colours of the render before last. A
        # no-op with nothing up, and never more than the float's own rectangle.
        self._show_float()
        self._revalidate_selection()
        # And the sprite object's pick beside it: Cols re-flows the frames, so a
        # pick that survives is at a different pixel than it was.
        self._revalidate_subsprite()
        # Follows the Pattern picker: a 2D pattern locks the rearrange tool out
        # (see rearrange.py), and nothing else tells it the pattern changed.
        self._sync_rearrange_actions()
        # And the stamp tool follows the *format*: a cell codec with no index
        # field has nothing for a stamp to set, and swapping to one reloads
        # through here.
        self._sync_stamp_actions()
        self._refresh_palette_dock()
        # Beside it, and for the same reason: the sheet is drawn in the
        # document's own colours, so anything that recolours the map recolours
        # what it draws from.
        self._refresh_tile_source()
        self._sync_nav()
        # After _sync_nav: the two bars are pages of one stack, and this is what
        # decides which of them the entry has controls for at all.
        self._sync_tilemap_bar()
        # And the Frame bar, which stands in the Arrangement row's slot on a
        # sprite map and is refilled from the view captured above.
        self._sync_frame_toolbar()
        # The pen's colour can move under the preview without the pen itself
        # changing (a palette edit, another palette row, a new format).
        self._sync_paint_preview()
        self._refresh_overlay()
        # Beside the decompression overlay, and for the same reason: both are tool
        # windows holding a picture of *this* entry, so both have to be told when
        # the entry underneath them changes.
        self._animation_action.setEnabled(self._animation_available())
        self._sync_animation()
        # Beside the player, and gated on the same entry for the same reason -
        # what differs is only how wide the gate is, since every sprite map has
        # subsprites where few have sequences.
        self._subsprites_action.setEnabled(self._subsprites_available())
        self._sync_subsprites()
        self._text_action.setEnabled(self._text_available())
        self._sync_text()
        # The third of the tool windows, and the checkbox that declares one. The
        # window shows the font a fontmap draws through, so it follows the entry
        # for the reason the other two do.
        self._sync_use_as_font()
        self._font_alphabet_action.setEnabled(self._font_alphabet_available())
        self._sync_font_alphabet()
        self._refresh_hex()
        # Rows owns its own enabled state (two different reasons to have no row
        # count to set), so it is refreshed here rather than gated below.
        self._sync_entire_file()
        # Palette Row likewise, and for a reason the capability table cannot hold: it
        # is the cell *format* that decides, not the content kind.
        self._sync_palette_row()
        # And the box beside it, grayed on the same direct-color test.
        self._sync_transparent_zero()
        # The clipboard and transform actions read the *document* as well as the
        # selection - whether its cells are editable, and which transforms its
        # format has a bit for - and both of those move without the selection
        # changing: a cell codec swapped on the toolbar reloads through here and
        # nothing else would re-decide them.
        self._sync_selection_actions()
        # Which shapes a drag may describe follows the kind on screen, not just
        # the mode the user is in - a tilemap is rectangle-only however it was
        # opened, so the entry changing has to re-decide it.
        self._sync_selection_shape()
        # Last, so its veto is the final word: every pass above enables controls
        # on grounds that are true in general and beside the point for a document
        # of the wrong kind (``docs/design/tilemap-entry.md`` §4).
        self._sync_capabilities()
        # After the veto, because the badges sit *inside* the codec groups it
        # hides and decide their own visibility on the plugin the picker names,
        # not on the kind (``main_window/inputs.py``).
        self._sync_inputs_badges()
        # Everything above landed in doc.view, which a project save writes out.
        self._refresh_project_modified()

    def _clamp_palette_row(self, palette: Palette) -> int:
        """Hold the palette row inside ``palette``; returns the row size.

        Switching to a shorter palette - a File palette holding a single row,
        say - must not leave the view pointing past it. Signals are blocked
        because this is a correction, not a user change, and must not re-enter
        the refresh that called it.
        """
        group = self._index_space()
        max_row = max(0, len(palette) - 1) // group
        if self._palette_row.value() > max_row:
            with signals_blocked(self._palette_row):
                self._palette_row.setValue(max_row)
        return group

    def _refresh_palette_dock(self) -> None:
        """Put the palette on screen into the swatch grid, readout and editor.

        Shared by the graphics view and the two document-less states - a palette
        file shown on its own, and the idle default - so the dock is filled the
        same way whatever is driving it, and a reload that recolors (or drops)
        the selected entry is picked up in all three.
        """
        palette = self._shown_palette()
        self._clamp_palette_row(palette)
        # Before the grid: the base decides which rows the marks below land on,
        # and it is shown or hidden by the same document that sizes them.
        self._sync_row_base()
        self._palette_panel.set_colors(palette.colors)
        # The active range and the selection's ring together: the range is the
        # selection's own row while the grid edits it, so the two are one
        # decision. Here as well as on the selection path because pinning,
        # unpinning, a cell edit and hiding the pinned render all move a mark
        # without moving the selection.
        self._sync_marked_palette_row()
        self._refresh_color_details()
        self._sync_color_editor()

    def _hex_addressing(
        self, base: int
    ) -> tuple[Callable[[int], str], Callable[[str], int | None]]:
        """The dump's two address maps: byte index to displayed address, and a
        typed address back to a byte index.

        Both fold in ``base``, so the dump prints what the navbar prints and its
        Go to box accepts what the navbar's offset box accepts - an address read
        off one surface can be typed into the other.
        """

        def to_index(text: str) -> int | None:
            value = self._parse_address(text)
            return None if value is None else value - base

        return (lambda index: self._format_offset(base + index)), to_index

    def _refresh_hex(self) -> None:
        """Feed the hex panel the file's bytes, anchored on the current offset.

        Cheap no-op while the dock is hidden (its usual state). The panel gets
        the *whole* file and renders only the rows on screen, so it can be
        scrolled anywhere; what this decides is where the dump lands when the
        offset moves - the row holding the current view origin - and which bytes
        are tinted as the ones the canvas is drawing.

        A tilemap entry's own bytes are its cells rather than these pixels, so it
        takes its own route (:meth:`_refresh_tilemap_hex`).
        """
        if not self._hex_dock.isVisible():
            return
        if self._doc is None:
            self._hex_panel.clear()
            return
        if self._doc.is_tilemap:
            self._refresh_tilemap_hex()
            return
        addr_of, parse_addr = self._hex_addressing(self._address_base())
        self._hex_panel.show_bytes(
            self._doc.pixel_data,
            self._byte_position(),
            addr_of,
            parse_addr,
            self._selection_byte_range(),
        )

    def _refresh_tilemap_hex(self) -> None:
        """The dump for a tilemap entry: its **cells**, not the tiles it draws.

        A tilemap document holds two files at once. Its own cells are the entry —
        what it saves, what a selection names positions in — while the bytes of
        whatever tile source it is bound to ride in ``pixel_data`` so that every
        tile path keeps working over the art (``docs/design/tilemap-entry.md``
        §8). Dumping the second would show the user a bank belonging to a
        different entry, with a highlight that could only be a coincidence; this
        shows the cells, so selecting one lights up the record behind it.

        There is no view window to anchor the dump to — a tilemap is always drawn
        entire — so it follows the **selection** instead, and picking a cell
        scrolls its bytes onto the top row. That is the panel's Follow selection
        switch at work, so turning it off holds the dump still here too
        (``anchor_is_selection`` tells it this anchor is the selection).
        """
        doc = self._doc
        assert doc is not None
        highlight = self._selection_byte_range()
        addr_of, parse_addr = self._hex_addressing(self._tilemap_address_base())
        self._hex_panel.show_bytes(
            doc.tilemap_data,
            highlight[0] if highlight is not None else 0,
            addr_of,
            parse_addr,
            highlight,
            anchor_is_selection=True,
        )
