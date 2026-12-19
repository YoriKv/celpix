"""Giving part of the picture a palette row of its own.

**One gesture, two stores.** Selecting something and saying "these draw through
row *n*" is one question, and the answer is kept wherever the document already
keeps such things: a pixel document has nothing in its bytes that could say a row,
so it becomes a pinned region held in the project; a tilemap's cells carry the
field already, so the same gesture writes it there and the file keeps it
(:meth:`~celpix.ui.main_window.tilemap_edit.TilemapEditMixin.
_assign_cell_palette_row`). The row picked, the base it is stored through, the
number over a tile and the ring in the palette grid are shared — only the store
differs. The rest of this module is the pinned half.

celPix renders everything through one global palette row, but a ROM's tile bank
usually isn't drawn under one palette: the status bar sits at palette 0, the player
at 3, the enemies at 5, because the hardware reads the row from tilemap or OAM
attributes that never travel with the pixel data. This tool records "these pixels
render through row *n*" so the whole sheet reads at once instead of a group at a
time.

Nothing moves and nothing is written. A pinned region is display state held in
``ViewOptions`` (:mod:`celpix.core.paletteregions`) and applied at the very end of
rendering, as a shift folded into the *displayed* indices — so an edit inside a
pinned region still stores the index it always did, and the pen still means what it
means everywhere else. That asymmetry is deliberate: the row is a property of how
the game draws these bytes, not of the bytes, so baking it into an edit would be
inventing data.

**The gesture takes the row from the Palette Row spinbox** rather than asking for it.
The row is already on screen and already selectable four ways — the spinbox, a
swatch click, the arrow keys, a drag across the grid — so a dialog would be a
worse way to say a thing the user has just finished saying. Set Palette Row, select the
tiles, pin.

What is **stored** is that row taken back through the entry's palette row base
(:attr:`~celpix.core.document.Document.palette_row_base`), because a region's row
is a *named* row like a cell's — the file's own numbering, which the base carries
onto the palette that got loaded. Both ends of that follow: pinning lands on the
colours that were selected, and moving the base afterwards re-aims every pin at
once, which is what a bank whose per-tile rows seeded them needs.

**A selection becomes pixel spans.** Bytes would not do: most retro codecs are
planar, so a byte is one bitplane row and a byte boundary lands nowhere in
particular in the picture — a byte span is only meaningful at whole-tile
granularity, and silently meaningless inside one. A pixel index is well defined for
every codec, so a span boundary is always one the user can see. It also makes the
2D wide-bitmap walk work rather than having to be locked out: there a tile owns no
contiguous pixel run either, so it contributes one span per pixel row
(:func:`~celpix.core.arrangement.tile_pixel_spans`). A **rectangle** is disjoint in
the picture even in 1D, so it is always taken tile by tile rather than as its
enclosing run; pinning a narrow rectangle must not colour everything between its
rows.

The consequence to know: a region follows the **picture**, not the data. Switching
bit depth re-cuts the bytes but leaves the tile grid alone, so a pinned region keeps
covering the art it was drawn over rather than the bytes it started on — which is
the right way round for a feature whose job is "colour what I am looking at".
"""

from __future__ import annotations

from dataclasses import replace
from functools import partial
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtGui import QKeySequence

from celpix.core.arrangement import tile_first_pixel, tile_pixel_spans
from celpix.core.palette import clear_zeros
from celpix.core.paletteregions import PaletteRegions
from celpix.core.quantize import ColorMatcher
from celpix.core.tilemap import Cell
from celpix.pipeline.pipeline import drawn_palette_row
from celpix.ui.main_window.capability_sync import Gesture
from celpix.ui.tools import EditMode
from celpix.ui.undo_commands import PaletteRegionsCommand
from celpix.ui.widgets import (
    counted,
    load_bool_setting,
    make_action,
)

# QSettings keys for the two "show me the pins" toggles. Local preferences rather
# than project state, for the reason the grid's are (``window.py``): what the pins
# *are* is a fact about the art and belongs to the entry, but whether you want
# them drawn or numbered says how you are reading the sheet right now — and
# carrying that in the .celpix would mean opening someone else's project changed
# your view.
SHOW_PALETTE_REGIONS_KEY = "view/show_palette_regions"
SHOW_PALETTE_ROWS_KEY = "view/show_palette_rows"
# And the third, for the same reason: whether a named row the palette row base
# pushes off the end of the palette wraps round or stops short is a way of
# reading a file against the colours in hand, not a property of either.
WRAP_PALETTE_ROWS_KEY = "view/wrap_palette_rows"


if TYPE_CHECKING:
    # For the checker only: a mixin is a slice of the window, so its
    # ``self`` is the window, widgets, state and all (see the package
    # docstring). At runtime it is a plain mixin.
    from celpix.ui.main_window.window import MainWindow as _Host
else:
    _Host = object


class PaletteRegionsMixin(_Host):
    """Pinned palette regions, a slice of the main window.

    Owns the gestures that pin and unpin the entry's
    :class:`~celpix.core.paletteregions.PaletteRegions` (stored on ``doc.view``)
    and the Palette menu's view toggles.
    """

    # -- state -------------------------------------------------------------
    def _init_palette_regions(self) -> None:
        """Seed the pinned-region state. Called from the window's constructor.

        The two gestures are built here rather than with the menu that shows
        them: the transform bar carries them as buttons and is assembled before
        any menu exists, so they have to be there first.
        """
        self._show_palette_regions = load_bool_setting(SHOW_PALETTE_REGIONS_KEY, True)
        # Whether each pinned tile is *labelled* with its row number, as
        # opposed to drawn through it. A local preference like the one above,
        # and off by default: a number over every pinned tile is a lot of ink
        # for something wanted in bursts.
        self._show_palette_rows = load_bool_setting(SHOW_PALETTE_ROWS_KEY, False)
        # Whether the palette row base wraps rather than stopping at the palette's
        # first row. Off by default: where a file's rows and the loaded palette
        # line up — the ordinary case — wrapping can only turn a base that is
        # wrong into art drawn through a plausible-looking row, where stopping
        # short leaves the mismatch on screen to be seen and corrected.
        self._wrap_palette_rows = load_bool_setting(WRAP_PALETTE_ROWS_KEY, False)
        # The palette grid's undo run while it edits the selection's row: a
        # token and the cells it was started over (:meth:`_grid_row_run`).
        self._grid_row_run: tuple[object, tuple[int, ...]] = (object(), ())
        self._build_pin_actions()

    def _palette_row_count(self) -> int:
        """How many palette rows the loaded palette serves at this bit depth.

        One more than the highest row anything may pin to. At 8bpp it is 1 for
        any ordinary palette, which is the honest answer rather than a special
        case: one row of 256 indices leaves nothing to pin *to*.
        """
        if self._doc is None:
            return 1
        return self._doc.palette_rows(self._index_space())

    def _max_palette_row(self) -> int:
        """The highest row the loaded palette can serve — the bound
        :meth:`~celpix.core.paletteregions.PaletteRegions.bounded` trims to."""
        return self._palette_row_count() - 1

    def _drawn_palette_row(self, row: int, space: int | None = None) -> int:
        """A **named** row as the palette row it is drawn through.

        The document's base applied, wrapping only where Wrap Palette Rows asks
        for it (:func:`drawn_palette_row`). Every reader of a stored row goes
        through here — the recolour, the label, the grid's mark — so a pinned
        tile and the ring pointing at its colours cannot disagree.

        ``space`` lets a caller resolving many rows hoist :meth:`_index_space` out
        of its loop. That resolves the codec through the registry on every call —
        cheap once, and the dominant cost when a stroke asks per tile.
        """
        doc = self._doc
        if doc is None:
            return row
        if space is None:
            space = self._index_space()
        # Capped like the render's, so the pen's shift is the one the picture took.
        return drawn_palette_row(
            row, doc.palette_row_base, doc.palette_row_wrap(space), 256 // space
        )

    def _active_palette_regions(self) -> PaletteRegions:
        """The regions in force for rendering — empty while the toggle is off.

        Bounded on every read rather than on assignment, because what makes a
        region unrenderable is the state *around* it: a shorter palette after a
        source switch, a re-read that truncated the data. The stored set is left
        alone so restoring the palette brings the regions back, exactly as the
        rearrangement survives a pattern that makes it inert.
        """
        if self._doc is None or not self._show_palette_regions:
            return PaletteRegions()
        doc = self._doc
        regions = doc.view.palette_regions
        if regions.is_empty():
            return regions
        return regions.bounded(
            doc.tile_count * doc.tile_width * doc.tile_height,
            self._max_palette_row(),
        )

    # -- the view toggle ---------------------------------------------------
    def _build_show_regions_action(self) -> None:
        """The view toggle, for the Palette menu beside the gestures it shows.

        On by default: pinning is only worth doing if the result is what you see,
        so the *off* state is the deliberate one — "show me the file's own
        reading for a moment". Whichever way it is left is remembered app-wide
        across launches (:data:`SHOW_PALETTE_REGIONS_KEY`), not per entry: it is
        a way of reading, and the pins it shows are what belongs to the entry.

        The shortcut is set for the label it puts in the menu and the F1 guide but
        given a widget context so it never fires here: bare letters are routed by
        the app-wide event filter, which yields to focused text inputs.
        """
        # Mnemonic "h": "S" is Pin Selection's and "P" Palette from Selection's,
        # both of which share this menu.
        self._show_palette_regions_action = make_action(
            self,
            "S&how Pinned Palette Colors",
            partial(
                self._persist_view_toggle,
                SHOW_PALETTE_REGIONS_KEY,
                "_show_palette_regions",
            ),
            tip="Draw pinned regions in their own palette rows (Shift+P)\n"
            "Off draws the whole view in one row",
            shortcut=QKeySequence("Shift+P"),
            context=Qt.ShortcutContext.WidgetShortcut,
            checkable=True,
            checked=self._show_palette_regions,
        )
        # The rows, as a separate switch from the colors. Seeing a tile drawn
        # through row 5 does not tell you it *is* row 5 — several rows often
        # share their first colors, and a bank seeded from a file's own table
        # (`session._seed_tile_palette_rows`) can carry dozens of them. So the
        # recolor can be shown without the numbers. Not the reverse on a pixel
        # view: a pin's number with its colors off would name a row the tile is
        # not drawn through, so the labels follow the recolor there.
        #
        # Not "pinned" rows: what it numbers is every *named* row, which on a
        # tilemap is the cells' own (`rendering._palette_row_labels`). The
        # recolour toggle above it stays about the pins alone — a map is drawn
        # through its cells' rows whether or not anything is switched on.
        self._show_palette_rows_action = make_action(
            self,
            "Show Palette &Rows",
            partial(
                self._persist_view_toggle, SHOW_PALETTE_ROWS_KEY, "_show_palette_rows"
            ),
            tip="Label each tile with its palette row\n"
            "Pinned rows on a pixel view, cell rows on a tilemap",
            checkable=True,
            checked=self._show_palette_rows,
        )
        # The third switch, and the one that is not about the pins alone: it says
        # how the palette row **base** behaves at the ends of the palette, which a
        # map's cells and a sprite's parts obey as much as a pinned row does. It
        # sits with these two because it is the same kind of thing — a way of
        # reading what is loaded, remembered app-wide and written to no project.
        # Every reader of a named row asks the document rather than the member
        # (`Document.palette_row_wrap`), so the refresh the toggle runs is what
        # lands it.
        #
        # Mnemonic "W": free in this menu, where "S", "P", "h" and "l" are taken.
        self._wrap_palette_rows_action = make_action(
            self,
            "&Wrap Palette Rows",
            partial(
                self._persist_view_toggle, WRAP_PALETTE_ROWS_KEY, "_wrap_palette_rows"
            ),
            tip="Wrap palette rows pushed past either end by Base Row\n"
            "Off clamps them at the first or last row",
            checkable=True,
            checked=self._wrap_palette_rows,
        )

    def _build_pin_actions(self) -> None:
        """The pin gestures, shared by the transform bar and two menus.

        Two act on the selection; Unpin All acts on the document, which is why it
        stays live with nothing selected — reaching every region by selecting it
        is exactly the work it exists to save.

        The first two also sit on the transform bar, which is text-only and has
        no room for a menu row's worth of words: ``iconText`` is what a
        QToolButton labels itself with, so it carries the short form while
        ``text`` stays the sentence the menus need.
        """
        # Mnemonic "S": "P" belongs to Palette from Selection beside it, and "N"
        # to New Slice, which shares the canvas menu with both.
        self._pin_palette_action = make_action(
            self,
            "Pin &Selection to Palette Row",
            self._pin_selection,
            tip="Draw the selected tiles in the current Palette Row",
        )
        self._pin_palette_action.setIconText("Pin")
        self._unpin_palette_action = make_action(
            self,
            "&Unpin Selection",
            self._unpin_selection,
            tip="Draw the selected tiles in the view's palette row again",
        )
        self._unpin_palette_action.setIconText("Unpin")
        # Mnemonic "l": "a" is Paste's in the canvas menu these three also sit in.
        self._unpin_all_action = make_action(
            self,
            "Unpin A&ll",
            self._unpin_all,
            tip="Remove every pinned region",
        )

    def _sync_pin_actions(self) -> None:
        """Enable the gestures only when there is a selection to act on, and word
        the assignment for the document it would act on.

        Unpin All is the exception to the first half: it needs pinned regions,
        not a selection.

        The assignment gesture is the exception to the second. It is one gesture
        with two stores (:meth:`_pin_selection`), and where it *puts* the row is
        the difference a user has to be told about: on a tilemap it edits the
        file, which is not what "pin" means anywhere else in celPix — a pin is
        display state the bytes know nothing about. So the label follows the
        kind, the way the tile-size caption does. It is also the one gesture with
        a **format** condition under the kind's: a cell with no palette field has
        nowhere to write a row (:meth:`~...tilemap_edit.TilemapEditMixin.
        _cell_palette_row_limit`), which is what a stamp layout's coordinate word
        answers — there the row belongs to the map being stamped, and that is
        where it is edited.

        This also owns the row **labels** toggle, which is no longer the pinned
        regions' alone: what it numbers is every named row, and a tilemap's cells
        are named rows (:meth:`~...rendering.RenderingMixin._palette_row_labels`).
        """
        doc = self._doc
        has_selection = doc is not None and bool(self._selection_tiles())
        pinned = doc is not None and not doc.view.palette_regions.is_empty()
        if doc is not None and doc.is_tilemap:
            text, short = "Set &Selection's Palette Row", "Set Row"
            tip = "Write the current Palette Row into the selected cells"
            writable = self._cell_palette_row_limit() is not None
        else:
            text, short = "Pin &Selection to Palette Row", "Pin"
            tip = "Draw the selected tiles in the current Palette Row"
            writable = True
        self._pin_palette_action.setText(text)
        self._pin_palette_action.setIconText(short)
        self._pin_palette_action.setToolTip(tip)
        self._pin_palette_action.setEnabled(has_selection and writable)
        self._unpin_palette_action.setEnabled(has_selection and pinned)
        self._unpin_all_action.setEnabled(pinned)
        self._show_palette_rows_action.setEnabled(self._has_named_palette_rows())

    def _has_named_palette_rows(self) -> bool:
        """Whether anything on screen can name a palette row of its own.

        What the row labels answer, and the one predicate for both stores: a
        pixel document always can (a pin is a gesture away, and none yet is a
        picture with no numbers on it rather than a control that means nothing),
        a tilemap can where its format gives a cell the field.

        Nothing open reads as a pixel document, the rule the capability pass
        follows (``capability_sync._content_kind``) — it is a preference about how
        you read a sheet, and it can be set before there is one.

        A **sprite object** cannot, though its subsprites carry rows: they sit at
        pixel offsets rather than in slots, so there is no square for a number to
        belong to — the same reason the tile-id labels skip it.
        """
        doc = self._doc
        if doc is None or not doc.is_tilemap:
            return True
        return doc.cells_carry_palette_rows and not doc.is_sprite

    # -- the gestures ------------------------------------------------------
    def _selection_spans(self) -> list[tuple[int, int]]:
        """The selected tiles as pixel spans in the document's pixel space.

        Tile by tile rather than as the selection's enclosing run: a rectangle is
        disjoint in the picture, and under the 2D walk even a single tile is. Each
        tile is resolved through the arrangement that is actually in force, so the
        spans name the pixels the user is looking at whatever the walk — and the
        rearrangement is resolved first, so pinning a tile that has been dragged
        elsewhere pins the tile, not the slot.
        """
        assert self._doc is not None
        doc = self._doc
        view_2d = self._two_d.isChecked()
        cols = self._columns.value()
        tile_rearrangement = self._active_tile_rearrangement()
        per_tile = doc.tile_width * doc.tile_height
        origin = self._offset * per_tile
        spans: list[tuple[int, int]] = []
        for tile in self._selection_tiles():
            if tile_rearrangement.is_identity():
                # Slot-relative, because that is what the 2D bitmap space is
                # anchored on; in 1D the two agree and this is just tile * area.
                for start, length in tile_pixel_spans(
                    tile - self._offset,
                    doc.tile_width,
                    doc.tile_height,
                    cols,
                    view_2d,
                ):
                    spans.append((origin + start, length))
                continue
            spans.append((tile_rearrangement.actual(tile) * per_tile, per_tile))
        return spans

    def _tile_first_pixels(self, tiles: list[int]) -> list[int]:
        """The pixel a region lookup resolves each of ``tiles`` by.

        A tile belongs to the region holding its **first** pixel, whatever the
        walk (``docs/design/palette-editing.md`` §3), and a rearrangement is
        resolved first: a region names where the tile *lives*, so dragging it
        elsewhere takes its row with it.
        """
        assert self._doc is not None
        doc = self._doc
        cols = self._columns.value()
        view_2d = self._two_d.isChecked()
        tile_rearrangement = self._active_tile_rearrangement()
        per_tile = doc.tile_width * doc.tile_height
        origin = self._offset * per_tile
        offsets = []
        for tile in tiles:
            if tile_rearrangement.is_identity():
                offsets.append(
                    origin
                    + tile_first_pixel(
                        tile - self._offset,
                        doc.tile_width,
                        doc.tile_height,
                        cols,
                        view_2d,
                    )
                )
                continue
            offsets.append(tile_rearrangement.actual(tile) * per_tile)
        return offsets

    def _tile_biases(self, tiles: list[int]) -> list[int] | None:
        """Index shifts for an arbitrary list of tiles, or None if none is pinned.

        What the clipboard image renders through, so a copied region leaves in the
        colours it was shown in. Takes the tiles it is given rather than a window,
        because a copy carries the *selection* — which for a rectangle is not a
        run — and must stay in step with it one for one.
        """
        assert self._doc is not None
        regions = self._active_palette_regions()
        if regions.is_empty():
            return None
        space = self._index_space()
        # None as the default, so an unpinned tile takes the view's row *without*
        # the base: the view's row is already a row of the loaded palette, and
        # only a pinned one is named relative to the file's own numbering.
        view_row = self._palette_row.value()
        rows = regions.rows_for(self._tile_first_pixels(tiles), None)
        return [
            (view_row if row is None else self._drawn_palette_row(row)) * space
            for row in rows
        ]

    def _sync_marked_palette_row(self) -> None:
        """Converge the palette grid's two selection-driven marks: the white
        active row and the blue ring at the selection's own row.

        Driven from three places, since each can move without the others: the
        selection pass (a different tile or cell), the palette refresh (a pin, an
        unpin, a row base, a cell edit, or the pinned render toggled off under a
        still selection), and a sprite object's pick, which is a selection of
        its own.

        **While the grid edits the selection's row** (:meth:`_edited_cell_rows`)
        the white outline *is* that row — the grid is the field's editor, so its
        own mark says what the field holds. Rows that differ outline nothing,
        the grid's reading of the spins' ``—``. Everywhere else the outline is
        Palette Row. The blue ring answers the same question throughout — the
        row the canvas selection draws in — so over an edited selection it sits
        inside the outline, which the panel insets it to read as.
        """
        direct = self._is_direct_color()
        group = self._index_space()
        rows = self._edited_cell_rows()
        shown = not direct if rows is None else len(rows) == 1
        self._palette_panel.set_active_range(
            self._outlined_palette_row() * group, group, shown=shown
        )
        # No ring under a direct-colour format: its pixels name no row to mark.
        self._palette_panel.set_marked_row(
            None if direct else self._selection_palette_row()
        )

    def _outlined_palette_row(self) -> int:
        """The row the palette grid outlines — what its row gestures act on.

        The selection's row, drawn, while the grid edits a selection that
        agrees on one (:meth:`_edited_cell_rows`); Palette Row otherwise,
        including over a selection whose rows differ, where the outline is
        hidden but a row the copy and paste of a palette row act on still has to
        be one (:meth:`~...color_editing.ColorEditingMixin._active_palette_row`).
        """
        rows = self._edited_cell_rows()
        if rows is not None and len(rows) == 1:
            return self._drawn_palette_row(next(iter(rows)))
        return self._palette_row.value()

    def _edited_cell_rows(self) -> set[int] | None:
        """The stored rows of the cells the palette grid is editing, or None.

        The grid edits the **selection's row** wherever there is a field to
        write it into and something selected to write: a tilemap, or a sprite
        map's pick, whose own cells carry a row
        (:meth:`~...tilemap_edit.TilemapEditMixin._cell_palette_row_limit` —
        a chained map's coordinate word has none), in tile mode, under an
        indexed format. Then a row chosen in the grid lands in the cells
        (:meth:`_on_palette_row_selected`) and Palette Row does not move: it is
        the row a *stamp* lays and the tile sheet is read in, and selecting
        cells is no reason to re-aim either — nor to put a step on the stack.

        Tile mode because the pixel eyedropper also selects a swatch
        (:meth:`~celpix.ui.palette_panel.PalettePanel.select_index`), and a
        colour sampled off the canvas is not a row the cells were given. With
        nothing selected — always, inside Edit Tiles on a grid map — the grid is
        Palette Row's pointer as on any other document.

        The file's own cells, as every writer of the field reads them
        (:meth:`~...tile_source_dock.TileSourceDockMixin._tile_source_row`).
        """
        doc = self._doc
        if (
            not self._cells_take_palette_row()
            or doc is None
            or not doc.cells
            or self._edit_mode is not EditMode.TILE
            or self._is_direct_color()
        ):
            return None
        picked = self._selected_cells()
        if not picked:
            return None
        return {doc.cells[at].palette_row for at in picked}

    def _selection_palette_row(self) -> int | None:
        """The palette row the selection draws through, when it names one itself.

        Three documents, three ways of naming it, one question. A **tilemap
        cell** and a **subsprite** carry a row in the file, so the row is theirs
        whatever the view is set to. On a **pixel** view nothing in the bytes
        says a row at all and the answer is a pinned region or nothing. All three
        are named rows, so all three come back through the base
        (:meth:`_drawn_palette_row`) — the mark rings the colours on screen.

        ``None`` unless the whole selection agrees on one row: a single mark
        cannot speak for a selection spanning two, and one that showed the first
        tile's row would be a quiet lie about the rest.
        """
        doc = self._doc
        if doc is None:
            return None
        if doc.is_sprite:
            # No cell grid to select in — the record under the last press is what
            # a sprite object answers with (``sprite_select.py``).
            sub = self._picked_subsprite_record()
            if sub is None:
                return None
            return self._drawn_palette_row(sub.palette_row)
        if doc.is_tilemap:
            if not doc.cells_carry_palette_rows:
                return None  # a coordinate cell has no row field to read
            # The **drawn** cells, at the positions the selection covers, which is
            # not the same list as the file's own: a chained map's cells are
            # coordinates and the row that reaches the screen is the source cell's
            # (:meth:`~celpix.core.document.Document.resolve`). The file's own word
            # there carries a 0 that is no row anybody chose — the row a stamp
            # draws through is not in the bytes this entry holds at all.
            cells = doc.laid_out_cells
            rows = {
                cells[at].palette_row
                for at in self._selected_positions()
                if 0 <= at < len(cells)
            }
            if len(rows) != 1:
                return None
            return self._drawn_palette_row(rows.pop())
        pinned = self._selection_pinned_row()
        return None if pinned is None else self._drawn_palette_row(pinned)

    def _selection_pinned_row(self) -> int | None:
        """The row the selection is pinned to, as **stored** — the caller applies
        the base.

        ``None`` unless every selected tile answers the same row: a single mark
        cannot speak for a selection spanning two, and one that showed only the
        first tile's row would be a quiet lie about the rest. ``None`` too when
        nothing is pinned, when nothing is selected, and while the pinned render
        is toggled off — the mark says where the colours on screen come from, so
        it goes away with them.
        """
        if self._doc is None:
            return None
        regions = self._active_palette_regions()
        if regions.is_empty():
            return None
        tiles = self._selection_tiles()
        if not tiles:
            return None
        # None as the default, which is how this asks *which* tiles are pinned
        # rather than what each renders through: a tile pinned to the row the
        # view is already on is a pin like any other, and the two questions have
        # different answers exactly there.
        rows = regions.rows_for(self._tile_first_pixels(tiles), None)
        first = rows[0]
        if first is None or any(row != first for row in rows):
            return None
        return first

    def _folds_palette_rows(self) -> bool:
        """:attr:`~celpix.core.document.Document.folds_palette_rows` for the entry
        on screen — the window's None-safe reading of it."""
        doc = self._doc
        return doc is not None and doc.folds_palette_rows

    def _cell_paint_base(self, cell: Cell, space: int | None = None) -> int:
        """How much of ``cell``'s picture is palette row rather than tile index.

        A tilemap whose format gives cells a palette row has that row folded into
        the **indices** (:func:`~celpix.pipeline.pipeline.expand_cells`), so what is
        composed is absolute palette indices while the tile behind it stores a
        row-relative one. This is the distance between the two, and it has to be
        the *same number going each way*: the pen adds it, so a stroke previews in
        the colours the cell is drawn in, and the commit takes it back off, so the
        tile stores what its format can hold. Anything that adds one and subtracts
        another bakes the difference into the file.

        **Zero where the format has no row field.** Nothing is folded in there;
        the map is composed row-relative and read under the view's own Palette Row at
        the colour table, exactly as a pixel document is
        (``docs/design/tilemap-entry.md`` §8) — so the pen writes what it always
        wrote and there is nothing to take back off.

        ``space`` is hoisted by the two per-cell loops that drive this — the pen
        and the commit — since resolving it goes through the registry and nothing
        about it moves during a gesture.
        """
        if not self._folds_palette_rows():
            return 0
        if space is None:
            space = self._index_space()
        return self._drawn_palette_row(cell.palette_row, space) * space

    def _row_fold_table(self, base: int, space: int) -> bytes:
        """The 256-entry lookup that takes a composed index into the row at
        ``base`` — what a cell there can actually store
        (:meth:`~celpix.core.index_grid.IndexGrid.remapped`).

        A composed pixel is ``row * space + stored``, and a tile holds only the
        ``stored`` part, so something has to come off. **Which** row's is the
        whole question: a pixel *painted* through this cell is already on this
        row and answers itself, but one **relocated** here — a float dragged
        across, a paste, a marquee flip spanning two rows — is on whatever row it
        was composed under, and neither taking this cell's base off it (which
        goes negative, blanking everything below the base) nor a plain remainder
        (which keeps the offset and so hands a grey off row 2 to whatever row 3
        happens to hold at that offset) means anything.

        So the row comes off **by color**: the entry on this row that shows the
        color the composed index names. A painted pixel still answers itself,
        exactly — its color is on this row by construction — and a relocated one
        lands on the nearest thing the destination can draw, which is what moving
        art between palette rows means. Where the color is on the row verbatim
        the index is recovered exactly, so a copy set back down where it was
        lifted is lossless.

        Indices past the palette have no color to match, and keep the remainder:
        it is what the render composed them from, and a table has to answer for
        all 256 either way.

        **Index 0 on a sprite object is the one exception**, and it is a symmetry
        rather than a special case: the sprite blit composes 0 *unbiased* — it is
        the hole a piece leaves for whatever is behind it, not a color of its row
        (:func:`~celpix.pipeline.render._transparent_shift`) — so what comes back
        off it is 0 whatever row the destination is on. Matched by color instead,
        a hole became whichever entry of the row looked most like the palette's
        first: transparency turned opaque by being cleared, or by being moved.

        Under **Transparent 0** the colors are the ones drawn, every row's index
        0 clear (:func:`~celpix.core.palette.clear_zeros`), on both sides of the
        match. A hole off any row then lands on this row's hole, and an opaque
        color never does, which is the rule a paste follows to get here
        (:meth:`~...pixel_edit.PixelEditMixin._pixel_import_target`): a clear
        pasted pixel is composed index 0 whatever row it is set down on.
        """
        assert self._doc is not None
        palette = self._doc.palette
        colors = [palette.color(i) for i in range(max(len(palette), base + space))]
        if self._doc.view.transparent_zero:
            colors = clear_zeros(colors, space)
        matcher = ColorMatcher(colors[base : base + space])
        table = bytearray(256)
        for i in range(256):
            if base <= i < base + space:
                table[i] = i - base
            elif i < len(palette):
                table[i] = matcher.match(colors[i])[0]
            else:
                table[i] = i % space
        if self._doc.is_sprite:
            table[0] = 0
        return bytes(table)

    def _pinned_palette_base(self, x: int, y: int) -> int:
        """The palette base the pixel at window position ``(x, y)`` is *shown* through.

        What the eyedropper has to sample against. The window grid it reads holds
        the stored index, which is deliberately unbiased — pinning never changes
        what an edit stores — so resolving that index against the view's own
        palette row would name the swatch the pixel *would* have had, not the one
        the user just clicked on. Inside a pinned region those are different
        colours, which is the whole point of the region.

        Falls back to the view's base wherever nothing is pinned, or when the
        position lands in a block-layout gap or past the last tile.

        A **tilemap** whose cells carry their own rows answers from the cell under
        the pixel instead. Pinned regions and per-cell rows are two answers to one
        question and the capability table keeps them apart (``PALETTE_REGIONS`` is
        absent from the kind), so the two branches can never both apply — and
        keeping them in one function is what stops the pen and the eyedropper
        disagreeing about which row they are working in.
        """
        assert self._doc is not None
        if self._folds_palette_rows():
            found = self._bank_tile_at_pixel(x, y)
            return (
                self._palette_base()
                if found is None
                else self._cell_paint_base(found[0])
            )
        if self._active_palette_regions().is_empty():
            return self._palette_base()
        tile_w, tile_h = self._pixel_tile_size()
        if tile_w <= 0 or tile_h <= 0:
            return self._palette_base()
        tile = self._cell_tile(self._view_layout(), x // tile_w, y // tile_h)
        if tile is None:
            return self._palette_base()
        biases = self._tile_biases([tile])
        return self._palette_base() if biases is None else biases[0]

    def _named_row_picked(self) -> int:
        """The Palette Row as a **named** row — what an assignment stores.

        The row taken back through the base, because both stores keep a *named*
        row and the base is applied again on the way out
        (:meth:`_drawn_palette_row`). So what lands is the colours the user had
        selected — under a base of 8, assigning while row 11 is picked stores 3
        and draws 11 — and re-aiming the whole entry with the base spin
        afterwards moves it with everything else, which is the point of storing
        it relative rather than absolute.

        The plain difference is what makes that true under **either** reading of
        the ends: it draws back through the base as the row that was picked
        whether or not the base wraps. Wrapping only normalizes it into the
        palette, so a row assigned under one setting means the same thing under
        the other.

        Shared by the two stores so they cannot disagree about what the gesture
        means: a pinned region and a cell's own field take the same number from
        the same place (:meth:`_pin_selection`).
        """
        return self._named_row(self._palette_row.value())

    def _named_row(self, drawn: int) -> int:
        """The **named** row that draws as palette row ``drawn`` — the inverse of
        :meth:`_drawn_palette_row`, for :meth:`_named_row_picked` and the grid's
        row edits alike. Negative where ``drawn`` sits below the base and the
        rows do not wrap: no stored row draws there."""
        assert self._doc is not None
        row = drawn - self._doc.palette_row_base
        wrap = self._doc.palette_row_wrap(self._index_space())
        return row % wrap if wrap else row

    def _on_palette_row_clicked(self, row: int) -> None:
        """A row left-clicked in the palette grid
        (:attr:`~celpix.ui.palette_panel.PalettePanel.palette_row_clicked`).

        A click is a row *chosen*, so it **starts** a new step where the grid is
        editing the selection's row: the scrub that follows the press, and the
        arrow presses after it, join that step (:meth:`_grid_row_run`). That is
        the whole of what sets it apart from :meth:`_on_palette_row_selected`.
        """
        if self._edited_cell_rows() is not None:
            self._grid_row_run = (object(), ())
        self._on_palette_row_selected(row)

    def _on_palette_row_selected(self, row: int) -> None:
        """A row the palette grid moved to — a click, the drag scrub, the arrow
        keys, or the pixel eyedropper's swatch.

        Where the grid edits the selection's row (:meth:`_edited_cell_rows`)
        the row lands in the selected cells and Palette Row stays put; anywhere
        else it moves Palette Row, whose ``setValue`` clamps to the spin's range
        and re-renders through the view-axis step.

        A run of moves over the same cells is **one step**: a drag across three
        rows on the way to the fourth is one choice, as a word typed is one in
        the text window. A row the field cannot hold — past the format's top, or
        below the base where the rows do not wrap — is refused with the reach
        stated rather than clamped onto a row nobody clicked — and the swatch the
        gesture already moved goes back into the outlined row, same column, so
        the colour editor and Paste act on a row the cells can use.
        """
        if self._edited_cell_rows() is None:
            self._palette_row.setValue(row)
            return
        named = self._named_row(row)
        limit = self._cell_palette_row_limit()
        assert self._doc is not None and limit is not None
        if not 0 <= named <= limit:
            low = self._drawn_palette_row(0)
            high = self._drawn_palette_row(limit)
            self.statusBar().showMessage(
                f"Palette row {row} is out of reach of these cells"
                f" (rows {low}-{high}) - nothing changed."
            )
            panel = self._palette_panel
            selected = panel.selected_index()
            if selected is not None:
                group = self._index_space()
                panel.reselect(self._outlined_palette_row() * group + selected % group)
            return
        self._set_cell_palette_row(named, run=self._grid_row_run_token())

    def _on_palette_row_pointed(self, row: int) -> None:
        """A row right-clicked in the palette grid, to open its menu on.

        Palette Row moves there as it always did, so the menu's palette-row copy
        and paste act on the row clicked — except where the grid edits the
        selection's row: opening a menu is no reason to rewrite cells, and the
        menu then acts on the selection's row, the one outlined.
        """
        if self._edited_cell_rows() is None:
            self._palette_row.setValue(row)

    def _grid_row_run_token(self) -> object:
        """The undo run a grid row edit joins — the current one while it is over
        the same cells, a fresh one once the selection has moved.

        Keyed on the cells rather than ended from the selection pass, because
        the step's own redo passes through the pick restore on a sprite map
        (:meth:`~...tilemap_edit.TilemapEditMixin._restore_record_pick`), and a
        run ended there would end on every scrubbed row.
        """
        cells = tuple(self._selected_cells())
        token, over = self._grid_row_run
        if over != cells:
            if over:
                token = object()
            self._grid_row_run = (token, cells)
        return token

    def _pin_selection(self) -> None:
        """Give the selection a palette row of its own — the Palette Row spin's.

        **One gesture, two stores.** A pixel document has nothing in its bytes
        that could say a row, so the answer is a pinned region held in the
        project; a tilemap's cells carry the field already, so the same gesture
        writes it there and the file keeps it
        (:meth:`~...tilemap_edit.TilemapEditMixin._assign_cell_palette_row`).
        Which one runs is the kind's, through the usual dispatch — what is shared
        is the row itself (:meth:`_named_row_picked`), so the two cannot drift
        into meaning different things by the number they land on.

        This body is the pixel one, as every shared gesture's is.
        """
        if self._doc is None or self._applying_undo:
            return
        if (assign := self._kind_handler(Gesture.ASSIGN_PALETTE_ROW)) is not None:
            assign()
            return
        spans = self._selection_spans()
        if not spans:
            return
        row = self._named_row_picked()
        before = self._doc.view.palette_regions
        after = before.assigned(spans, row)
        if after == before:
            return  # already pinned there — not a history step
        shown = self._drawn_palette_row(row)
        self._push_command(
            PaletteRegionsCommand(
                self,
                self._workspace.current,
                f"pin palette row {shown}",
                before,
                after,
            )
        )
        count = len(self._selection_tiles())
        self.statusBar().showMessage(
            f"Pinned {counted(count, 'tile')} to palette row {shown}."
        )

    def _unpin_selection(self) -> None:
        """Return the selection to the view's own palette row."""
        if self._doc is None or self._applying_undo:
            return
        spans = self._selection_spans()
        if not spans:
            return
        before = self._doc.view.palette_regions
        after = before.cleared(spans)
        if after == before:
            return
        self._push_command(
            PaletteRegionsCommand(
                self,
                self._workspace.current,
                "unpin palette row",
                before,
                after,
            )
        )
        count = len(self._selection_tiles())
        self.statusBar().showMessage(f"Unpinned {counted(count, 'tile')}.")

    def _unpin_all(self) -> None:
        """Drop every pinned region at once.

        The undoable escape hatch from a sheet that has been pinned into a mess:
        unpinning by selection cannot reach a region the user can no longer find.
        """
        if self._doc is None or self._applying_undo:
            return
        before = self._doc.view.palette_regions
        if before.is_empty():
            return
        self._push_command(
            PaletteRegionsCommand(
                self,
                self._workspace.current,
                "unpin all palette rows",
                before,
                PaletteRegions(),
            )
        )
        self.statusBar().showMessage("Unpinned every region.")

    def _set_palette_regions(self, regions: PaletteRegions) -> None:
        """Land a set of regions on the entry's view — :class:`PaletteRegionsCommand`'s
        apply, which has reached the entry first. Stored unbounded, as given:
        :meth:`_active_palette_regions` clips on read. Rebuilds the view, since it
        changes how slots are colored, and that refresh is also what drops the
        pen's cached bias map."""
        assert self._doc is not None
        self._doc.view = replace(self._doc.view, palette_regions=regions)
        # Unpin All hangs off whether anything is pinned rather than off the
        # selection, so a pin or unpin has to re-arm it.
        self._sync_pin_actions()
        self._refresh_view()
