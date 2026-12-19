"""Pixel-mode editing: the drawing tools, the pen, and the tools rail.

This mixin is the brain of pixel mode. It owns the edit-mode switch, the active
tool, the pen color, and the machinery that turns a canvas gesture into an
undoable edit — plus the floating pixel selection and pixel clipboard, whose
pixel-mode branches of the shared gestures live with those gestures in
:mod:`~celpix.ui.main_window.clipboard_ops`,
:mod:`~celpix.ui.main_window.selection` and
:mod:`~celpix.ui.main_window.transform`. It is a slice of
:class:`~celpix.ui.main_window.window.MainWindow`, so it reaches the window's
live ``_doc`` and reuses
:class:`~celpix.ui.main_window.tile_bytes.TileBytesMixin`'s decode/encode helpers
through ``self`` rather than re-deriving them.

**The round-trip.** Every pixel edit rides the same path (see the module for the
compositor's inverse, :func:`~celpix.core.arrangement.split_grid`)::

    decode_run(offset, cols*rows)          # storage-order tiles, 2D reflow absorbed
      → compose_tiles(...)                 # the exact image on screen
        → a core.draw tool mutates the grid
          → split_grid(...)                # back to storage-order tiles
            → _apply_tile_edit(...)        # one undoable byte splice

Only the tiles that actually changed are re-encoded (the min..max touched slot),
so untouched tiles are never round-tripped and the undo step is the edit, not the
whole window.

**The float.** A selection whose pixels have been picked up — by a move or a
paste — is *in the air*: it hides what is under it and shows its source blank,
but the document is untouched for as long as it hovers. It comes down when the
selection is cleared or replaced (and on the paths that can't keep it: a drawing
gesture, leaving pixel mode, switching entry, a write), and only then does one
edit blank the source and overwrite the destination. Everything else about a
float is display state, which is why undo can carry one (:class:`FloatState`):
dropping it back out of the air reveals the pixels exactly where they still are.
Coming down is one step *with* the float (see :meth:`_float_leaves_the_air`), so
undoing a landing lifts the same pixels back up rather than leaving them looking
floating but really down.
"""

from __future__ import annotations

import operator
from contextlib import contextmanager
from dataclasses import replace
from typing import TYPE_CHECKING

from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QApplication

from celpix.core import ceil_div, draw
from celpix.core.arrangement import split_grid
from celpix.core.errors import PipelineError
from celpix.core.index_grid import IndexGrid
from celpix.core.palette import clear_zeros, format_argb
from celpix.core.quantize import QuantizeReport
from celpix.core.tilemap import cell_orientation
from celpix.core.tilerearrangement import unapply_orientation
from celpix.pipeline import importer, pipeline
from celpix.plugins.builtins.palette_swatch import SWATCH
from celpix.ui import clipboard, render_bridge
from celpix.ui.tools import SPEC_BY_TOOL, TOOL_BY_KEY, EditMode, Gesture, Tool
from celpix.ui.tools_panel import ToolsPanel
from celpix.ui.undo_commands import FloatState, PixelSelectionCommand
from celpix.ui.widgets import (
    counted,
    load_enum_setting,
    save_enum_setting,
    signals_blocked,
)

# QSettings key for the active tool (an interaction preference, like the
# selection shape). The edit *mode* deliberately starts in Tile each launch — a
# safe default that one toggle click leaves.
CURRENT_TOOL_KEY = "view/tool"


if TYPE_CHECKING:
    # For the checker only: a mixin is a slice of the window, so its
    # ``self`` is the window, widgets, state and all (see the package
    # docstring). At runtime it is a plain mixin.
    from celpix.ui.main_window.window import MainWindow as _Host
else:
    _Host = object


class PixelEditMixin(_Host):
    """The drawing tools and pixel-mode state for the main window.

    See the module docstring for the round-trip every edit rides and for how this
    mixin relates to the selection/transform ones.
    """

    # -- state & construction ---------------------------------------------
    def _init_pixel_edit(self) -> None:
        """Seed pixel-mode state; called from the window's ``__init__`` before the
        transform toolbar (which reads ``_edit_mode`` to set the toggle) is built."""
        self._edit_mode = EditMode.TILE
        self._tool = load_enum_setting(CURRENT_TOOL_KEY, Tool.PENCIL)
        # A direct-color eyedropper stores its picked ARGB here (indexed views
        # drive the pen off the palette selection instead); cleared when the user
        # picks a palette swatch, so a click always takes the pen back.
        self._pen_argb: int | None = None
        # Live-stroke scratch: the clean composed window at press time, the
        # working copy the pen paints into, and the last committed preview grid.
        self._stroke_active = False
        # The tool the stroke began with. Its spec is what paints every sample
        # and names the step, so a number key picking another tool mid-drag
        # cannot hand the stroke a tool that does not rasterize (Select, Fill).
        self._stroke_spec = None
        self._stroke_base_grid = None
        self._stroke_grid = None
        self._stroke_anchor = (0, 0)
        self._stroke_last = (0, 0)
        # Pixel selection & floating selection. The marquee is a pixel rectangle;
        # a float is a lifted grid hovering at ``_float_pos``, and while one is in
        # the air it *is* the selection, so the marquee tracks it.
        # ``_float_source_rect`` is the hole a *move* owes — shown blank while the
        # pixels are up, written only when they land — and None for a paste, which
        # removes nothing. ``_float_offset`` is the grab point within the float
        # while dragging.
        self._marquee: QRect | None = None
        self._marquee_anchor = (0, 0)
        # The selection as it stood when the current gesture began, so the step it
        # pushes can put it back (see _marquee_press / _marquee_release).
        self._marquee_before: QRect | None = None
        # Whether the press in progress is what lifted the live float (a
        # double-click discards such a float, but sets down one it merely grabbed).
        self._lifted_on_press = False
        # True from a Select press to its release: the drag is live and records
        # nothing until then (see _abort_live_gestures for why that matters).
        self._marquee_gesture = False
        self._float_grid = None
        self._float_pos = (0, 0)
        self._float_source_rect: QRect | None = None
        self._float_offset = (0, 0)
        # The window's per-pixel palette-row shifts (:meth:`_window_bias_map`),
        # built on first use after each refresh: a stroke previews on every
        # mouse move, and the pins cannot change without a refresh in between.
        # A one-tuple so "not built yet" and "nothing pinned" (None) differ.
        self._bias_map_cache: tuple[IndexGrid | None] | None = None

    def _build_tools_bar(self) -> ToolsPanel:
        """The drawing-tools rail down the canvas's right edge.

        A plain widget dropped into the canvas layout beside the transform toolbar
        (not a dock), so both read as toolbars belonging to the editing surface.
        Returned for the window to place; disabled until pixel mode with a document
        is active — the tools have nothing to act on otherwise.

        Tile mode is itself a selection mode, so the rail opens showing Select
        rather than the saved pixel tool (the window always starts in tile mode).
        """
        self._tools_panel = ToolsPanel()
        if self._edit_mode is EditMode.TILE:
            self._tool = Tool.SELECT
        self._tools_panel.set_tool(self._tool)
        self._tools_panel.tool_selected.connect(self._on_tool_selected)
        self._tools_panel.setEnabled(False)
        return self._tools_panel

    def _connect_pixel_palette(self) -> None:
        """Picking a palette swatch takes the pen back from a direct-color eyedrop.

        Wired once the palette dock exists (the rail is built earlier, with the
        canvas layout, so this connection can't ride along in its builder)."""
        self._palette_panel.color_selected.connect(self._on_pen_color_selected)

    def _connect_pixel_canvas(self) -> None:
        """Wire the canvas's pixel gestures to the tool handlers (called once the
        canvas exists)."""
        self._canvas.pixel_pressed.connect(self._on_pixel_pressed)
        self._canvas.pixel_moved.connect(self._on_pixel_moved)
        self._canvas.pixel_released.connect(self._on_pixel_released)
        self._canvas.pixel_double_clicked.connect(self._on_pixel_double_clicked)

    # -- mode switching ----------------------------------------------------
    def _set_edit_mode(self, mode: EditMode) -> None:
        """Switch tile ⇄ pixel editing and converge every surface with it.

        Pixel mode is rectangle-only, so the Selection Shape picker is forced to
        Rectangle and disabled (their saved preference is preserved, restored on
        the way back); the canvas switches to painting; the tools rail arms; the
        Block transform group hides. Any tile selection is dropped so its
        highlight doesn't linger over the paint surface — and the status line
        with it, which otherwise still announces a selection that is gone. Pixels
        still in the air are set down: the tile surface has nowhere to keep them.

        Pixel mode also **disarms the rearrange tool**: the two are exclusive, and
        each owns the same drag. Which one a press belongs to would otherwise be a
        guess, and the tool's flips look like the destructive ones while doing
        something else entirely.
        """
        if mode == self._edit_mode:
            return
        if mode is EditMode.PIXEL:
            self._set_rearranging(False)
            self._set_stamping(False)
        self._commit_float()
        self._edit_mode = mode
        pixel = mode is EditMode.PIXEL
        with signals_blocked(self._edit_mode_action):
            self._edit_mode_action.setChecked(pixel)
        self._canvas.set_edit_mode(mode)
        self._sync_selection_shape()
        self._clear_stroke()
        self._marquee_gesture = False  # the canvas drops the drag with the mode
        self._clear_pixel_selection()
        self._clear_selection()
        self.statusBar().clearMessage()
        if not pixel:
            # Tile mode selects rather than paints, so swap to Select: the rail
            # keeps that button checked (highlighted as the active tool) even while
            # the whole rail is disabled, so it still reads as what a drag does.
            self._on_tool_selected(Tool.SELECT)
        self._sync_edit_mode_ui()
        if self._doc is not None:
            self._refresh_view()

    def _sync_edit_mode_ui(self) -> None:
        """Show/hide the mode-dependent transform-bar groups and the tools rail.

        The rail follows the same per-document answer the two mode toggles do —
        a map bound to art can be painted on, an unbound one or a sprite object
        cannot — but the toggles themselves are set in one place, beside each
        other (:meth:`~...selection.SelectionMixin._sync_edit_actions`). Setting
        an action's enabled state from two passes is what taking it out of
        ``_GATE_OWNS`` was meant to stop.
        """
        pixel = self._edit_mode is EditMode.PIXEL
        # Swap the visible transform groups: Tile + Block for tile editing, the
        # dedicated Pixel group for pixel editing (see transform.py).
        self._sync_transform_bar_mode()
        self._tools_panel.setEnabled(pixel and self._pixel_edit_available())
        self._sync_paint_preview()
        self._sync_transform_actions()

    def _on_tool_selected(self, tool: Tool) -> None:
        # Picking a tool leaves a live float alone: a selection is dropped by
        # clearing it or by making a new one, not by reaching for another tool.
        self._tool = tool
        save_enum_setting(CURRENT_TOOL_KEY, tool)
        self._tools_panel.set_tool(tool)
        self._sync_paint_preview()  # a different tool may not paint at all

    # -- pen ---------------------------------------------------------------
    def _on_pen_color_selected(self, _index: int) -> None:
        """A palette-swatch pick takes the pen back from a direct-color eyedrop."""
        self._pen_argb = None
        self._sync_paint_preview()

    def _pen_value(self) -> int:
        """The value the pen writes into the working grid.

        Indexed views store an index *within the active palette row* (0..space-1),
        so the pen is the selected swatch minus the palette base; direct-color
        views store an ARGB — a picked one, else the selected swatch's color.
        """
        assert self._doc is not None
        selected = self._palette_panel.selected_index()
        if self._is_direct_color():
            if self._pen_argb is not None:
                return self._pen_argb
            return self._doc.palette.color(selected if selected is not None else 0)
        base = self._palette_base()
        if selected is None:
            return 0
        return max(0, min(selected - base, self._pixel_values() - 1))

    def _sync_paint_preview(self) -> None:
        """Arm the canvas's one-pixel pen preview for the active drawing tool.

        Only the tools that lay down paint get it — the eyedropper samples and the
        marquee selects, so neither previews a colour. Called wherever the pen, the
        tool, the palette or the mode can have moved under it.
        """
        drawing = {Gesture.FREEHAND, Gesture.SHAPE, Gesture.FILL, Gesture.REPLACE}
        if (
            self._doc is None
            or self._edit_mode is not EditMode.PIXEL
            or SPEC_BY_TOOL[self._tool].gesture not in drawing
        ):
            self._canvas.set_paint_preview(None)
            return
        self._canvas.set_paint_preview(QColor.fromRgba(self._pen_color_argb()))

    def _pen_color_argb(self) -> int:
        """The ARGB the pen would write — what the preview shows.

        Direct-colour views carry the ARGB in the pen value itself; indexed views
        carry an index *within* the active palette row, so it is rebased to an
        absolute palette index before the lookup.
        """
        assert self._doc is not None
        value = self._pen_value()
        if self._is_direct_color():
            return value
        base = self._palette_base()
        return self._doc.palette.color(base + value)

    # -- the window-grid round-trip ---------------------------------------
    def _window_grid(self):
        """The composed image of the visible window — what the canvas shows.

        ``None`` when the run won't decode. The same compose the copy path uses,
        so a pixel edit works on exactly the pixels on screen.

        A **tilemap** is composed by the renderer's own path instead. It has no
        view window for the three numbers below to address — Cols counts cells
        rather than tiles and the offset addresses a coordinate space it has not
        got — and, more to the point, its ``pixel_data`` is the tile *bank*: a
        decode of it would compose the bank in bank order, which is not the
        picture on screen. Going through
        :func:`~celpix.pipeline.pipeline.tilemap_image` is what makes the grid the
        user is painting on the same one the canvas drew
        (``docs/design/tilemap-entry.md`` §8.4). The grid comes back freshly
        composed, so it is safe to paint into; only the *tiles* inside
        ``expand_cells``' memos are shared, and nothing here writes to those.
        """
        assert self._doc is not None
        if self._doc.is_tilemap:
            try:
                return pipeline.tilemap_image(
                    self._doc, self._registry, self._tilemap_columns()
                ).grid
            except PipelineError as exc:
                self._report(exc)
                return None
        cols, rows = self._columns.value(), self._view_rows()
        tiles = self._decode_run(self._offset, cols * rows)
        if not tiles:
            return None
        # The renderer's compose, not a bare `compose_window` at Rows: the canvas
        # stops at the last row the data fills, and a grid padded out to Rows
        # would put blank rows under a stroke's preview that nothing can be
        # written to (the write path stops at the data's end).
        return pipeline.compose_tiles(tiles, self._view_layout(), rows)

    def _clear_rect(self, grid, rect: QRect) -> None:
        """Empty ``rect`` in ``grid`` — what Cut/Clear and a lifted move leave.

        **Empty is index 0 of the row the pixel is drawn through**, not of the
        palette. On a map that folds its rows into the indices, a cell drawn
        through row 3 cannot show the palette's first entry at all, so blanking to
        it left the commit resolving that colour into row 3 by nearest match — a
        Clear that painted the closest thing to entry 0 rather than clearing. The
        row is the destination's, so it is the same per-pixel question the pen
        asks, and it goes through the same answer (:meth:`_paint_pixels`).

        **Unmasked**, unlike a tool's paint, and that is the difference worth
        stating: the marquee *is* what asked for the blanking in Cut and Clear, and
        by the time a lifted float owes its hole the marquee has travelled with
        the float — so masking would leave a move's source exactly as it was.

        The straight blit stays for everything with no row folded in — every pixel
        document, and every map composed row-relative — where the two readings of
        "0" are the same number and a per-pixel walk would buy nothing. **A sprite
        object keeps it too**, for the opposite reason: index 0 is the hole a piece
        leaves and the blit composes it unbiased, so a stored 0 shows as 0 there
        and writing the row's base would preview a colour where the commit is
        about to put transparency (:meth:`~...palette_regions.
        PaletteRegionsMixin._row_fold_table`).
        """
        doc = self._doc
        if not self._folds_palette_rows() or doc is None or doc.is_sprite:
            draw.clear_region(grid, rect.x(), rect.y(), rect.width(), rect.height())
            return
        pixels = [
            (x, y)
            for y in range(rect.y(), rect.y() + rect.height())
            for x in range(rect.x(), rect.x() + rect.width())
        ]
        self._paint_pixels(grid, pixels, 0, masked=False)

    def _paint_pixels(
        self, grid, pixels, value: int | None = None, *, masked: bool = True
    ) -> None:
        """Set ``pixels`` on ``grid`` to the pen (or ``value``), clipped to bounds.

        **A selection is a mask**: while a marquee is up, every tool paints only
        inside it, so a stroke can be run right across an edge without touching
        what is beyond it. The single choke point every tool's paint goes through,
        so none of them can be clipped and the rest not. ``masked=False`` is for
        the one caller that is not a tool and whose rectangle is the gesture
        itself (:meth:`_clear_rect`).

        It is also where a tilemap's **palette row** is put on. The pen carries a
        row-relative index — the one a tile stores — while a map that folds its
        rows into the indices is composed in absolute ones, so painting the bare
        value would preview the stroke through row 0 with its neighbours in row 3.
        The row is the *destination cell's*, so it cannot be resolved once for the
        gesture; it is resolved per **tile** and taken back off at the commit
        (:meth:`~...palette_regions.PaletteRegionsMixin._cell_paint_base`).

        Per **tile** on a grid map, because a cell's row is constant across one and
        the lookup behind it walks the map: asked per pixel, a fill over a large
        map would resolve the same cell tens of thousands of times. What the
        lookup needs is hoisted for the same reason (:meth:`~...selection.
        SelectionMixin._bank_pixel_hoist`).

        Per **pixel** on a sprite object, and there is no cheaper answer: its
        pieces sit at signed offsets that are mostly not tile-aligned and they
        overlap, so one canvas tile routinely spans two rows and caching a base
        across it would paint the second piece in the first one's colours (§8.5).
        """
        if value is None:
            value = self._pen_value()
        if self._palette_view_active():
            # A swatch is one palette entry, and an entry is one color: any
            # gesture that touches a swatch recolors the whole of it, so the pen
            # sets an entry rather than leaving a dot the encode would discard
            # (``plugins/builtins/palette_swatch.py``).
            pixels = self._whole_swatches(pixels)
        w, h = grid.width, grid.height
        tile_w, tile_h = self._pixel_tile_size()
        doc = self._doc
        if (
            not self._folds_palette_rows()
            or doc is None
            or not doc.is_tilemap
            or tile_w <= 0
            or tile_h <= 0
        ):
            for px, py in self._clipped(pixels, w, h, masked):
                grid.set(px, py, value)
            return
        hoist = self._bank_pixel_hoist()
        space = self._index_space()
        # None where a tile is not one owner's to cache against — see above.
        bases: dict[tuple[int, int], int] | None = None if doc.is_sprite else {}
        for px, py in self._clipped(pixels, w, h, masked):
            if bases is None:
                found = self._bank_pixel_at(px, py, hoist)
                base = 0 if found is None else self._cell_paint_base(found[0], space)
            else:
                at = (px // tile_w, py // tile_h)
                base = bases.get(at)
                if base is None:
                    found = self._bank_pixel_at(px, py, hoist)
                    base = bases[at] = (
                        0 if found is None else self._cell_paint_base(found[0], space)
                    )
            grid.set(px, py, value + base)

    @staticmethod
    def _whole_swatches(pixels):  # noqa: ANN001, ANN205 - a pixel iterable in and out
        """Every pixel of each swatch any of ``pixels`` falls in, once each.

        Swatches are :data:`~celpix.plugins.builtins.palette_swatch.SWATCH`
        squares aligned to the window grid — a tile is a whole number of them
        and tiles compose at their own boundaries — so the square is found by
        rounding down and never has to ask which tile it is in.
        """
        cells = {(px // SWATCH, py // SWATCH) for px, py in pixels}
        return [
            (cx * SWATCH + dx, cy * SWATCH + dy)
            for cx, cy in sorted(cells)
            for dy in range(SWATCH)
            for dx in range(SWATCH)
        ]

    def _clipped(self, pixels, w: int, h: int, masked: bool = True):
        """``pixels`` that a tool is allowed to paint — the clip rule, once.

        **A selection is a mask**, and this is where that is enforced, so the two
        paint loops above cannot enforce it differently. Bounds first, then the
        marquee: a stroke run across a selection's edge marks only what is inside
        it, and one run off the image marks nothing rather than wrapping.

        The bounds are not optional; only the mask is (``masked=False``), and the
        two are separate because a rectangle that *is* the gesture still must not
        write off the edge of the picture.
        """
        mask = self._marquee if masked else None
        for px, py in pixels:
            if 0 <= px < w and 0 <= py < h and (mask is None or mask.contains(px, py)):
                yield px, py

    def _render_preview(self, grid) -> None:
        """Show a working grid on the canvas without committing it (live preview).

        A tilemap goes through the **renderer's own** color-table chooser
        (:meth:`~...rendering.RenderingMixin._tilemap_grid_image`) rather than a
        copy of it, so the stroke under the cursor is drawn exactly the way the
        committed result will be. A pixel document goes through the float's
        (:meth:`_region_image`), under the view's Palette Row and Transparent 0
        as its finished render is, so index 0 does not turn opaque under a stroke.
        """
        assert self._doc is not None
        if self._doc.is_tilemap:
            # With the undrawn positions, not without them. The *committed*
            # picture has them painted, so passing them is what leaves the
            # positions this stroke is not touching alone — omitting them is what
            # changes them, flashing a map's blank cells back to their PNL panel
            # content for as long as a stroke or a float is up.
            self._canvas.set_image(self._tilemap_grid_image(grid, self._grid_hidden()))
            return
        self._canvas.set_image(self._window_region_image(grid, 0, 0))

    def _commit_grid(
        self, grid, base_grid, text: str, *, no_op_step: bool = True
    ) -> int:
        """Write only the tiles that differ between ``base_grid`` and ``grid``.

        Both are split back into storage-order tiles; the changed slots form a
        contiguous span (``min..max``) that goes out as one ``_apply_tile_edit``,
        so untouched tiles are never re-encoded. Always ends with a real
        ``_refresh_view`` — that repaints the committed result, and cleanly
        reverts a transient preview when nothing changed.

        ``no_op_step`` records a gesture that changed nothing as an empty step
        anyway, so a *painting* interaction always costs one step. Selection
        gestures pass ``False``: dropping a float back where it started is not an
        edit, and shouldn't litter the history. So do callers inside a macro,
        which already has its step — and whose pushes do not move the stack's
        index, which is how "nothing was recorded" is asked here.
        """
        assert self._doc is not None
        if self._doc.is_sprite:
            return self._commit_sprite_grid(grid, base_grid, text, no_op_step)
        pushed_from = self._undo_stack.index()
        tw, th = self._doc.tile_width, self._doc.tile_height
        layout = self._view_layout()
        base_tiles = split_grid(base_grid, tw, th, layout)
        new_tiles = split_grid(grid, tw, th, layout)
        changed = [i for i in range(len(base_tiles)) if base_tiles[i] != new_tiles[i]]
        tilemap = self._grid_tilemap()
        written = 0
        if changed and tilemap is not None:
            written = self._apply_bank_tile_edit(
                self._bank_tiles_from(tilemap, changed, new_tiles), text
            )
        elif changed:
            lo, hi = changed[0], changed[-1]
            written = self._apply_tile_edit(
                self._offset + lo, new_tiles[lo : hi + 1], text
            )
        if no_op_step and self._undo_stack.index() == pushed_from:
            # The gesture happened but wrote no bytes — still one interaction, so
            # it takes a step of its own rather than vanishing from the history.
            # Asked of the stack rather than of ``changed``: a grid can differ
            # and still encode to the bytes already there (a pixel the codec
            # cannot hold, a slot past the file's end), and the write path skips
            # such an edit rather than pushing it.
            self._push_pixel_interaction(self._marquee, self._marquee, text)
        self._refresh_view()
        return written

    def _commit_sprite_grid(self, grid, base_grid, text: str, no_op_step: bool) -> int:  # noqa: ANN001 — two IndexGrids
        """:meth:`_commit_grid` for a sprite object — the same write, per pixel.

        A grid map can diff whole slots because a cell owns a canvas tile. An
        object cannot: its pieces sit at signed offsets that are mostly not
        tile-aligned and they overlap, so one canvas tile routinely holds parts of
        three, and splitting the sheet into slots would attribute a whole tile to
        whichever piece happened to claim its corner (§8.5). So the diff is per
        pixel and so is the lookup, which is the cost of the shape rather than a
        choice — hoisted as far as it goes
        (:meth:`~...selection.SelectionMixin._bank_pixel_hoist`).

        The result is still ``{index: tile}``, and for the reason a map's is: the
        picture is a many-to-one scatter of the bank, one gesture can reach a tile
        from several pieces, and the last write wins. Each edited tile starts as a
        **copy of the bank's own**, so the pixels this stroke did not touch are
        the ones the file already had — the diff says nothing about them, and a
        blank tile would erase every one.
        """
        assert self._doc is not None
        pushed_from = self._undo_stack.index()
        source = pipeline.tile_bank(self._doc, self._registry)
        hoist = self._bank_pixel_hoist()
        space = self._index_space()
        folds = self._folds_palette_rows()
        tables: dict[int, bytes] = {}
        edits: dict[int, object] = {}
        for py in range(min(grid.height, base_grid.height)):
            for px in range(min(grid.width, base_grid.width)):
                value = grid.get(px, py)
                if value == base_grid.get(px, py):
                    continue
                found = self._bank_pixel_at(px, py, hoist)
                if found is None:
                    continue
                owner, index, tx, ty = found
                tile = edits.get(index)
                if tile is None:
                    tile = edits[index] = source[index].copy()
                # The row the render folded in comes back off here, per pixel and
                # by colour for the reason :meth:`_bank_tiles_from` gives: the
                # pixels arriving may have been painted through this piece or
                # moved in from one on another row, and only a colour answers for
                # both. Index 0 is unmoved either way — the sprite blit keeps it
                # transparent rather than shifting it (``_transparent_shift``).
                #
                # Cached per row and not per piece: a sprite's pieces overlap on
                # a handful of rows between them, and building the table is a
                # scan of the palette.
                if folds and tile.bytes_per_pixel == 1:
                    piece_base = self._cell_paint_base(owner, space)
                    table = tables.get(piece_base)
                    if table is None:
                        table = tables[piece_base] = self._row_fold_table(
                            piece_base, space
                        )
                    value = table[value]
                tile.set(tx, ty, value)
        written = 0
        if edits:
            written = self._apply_bank_tile_edit(edits, text)
        if no_op_step and self._undo_stack.index() == pushed_from:
            self._push_pixel_interaction(self._marquee, self._marquee, text)
        self._refresh_view()
        return written

    def _bank_tiles_from(
        self, doc, changed: list[int], tiles: list
    ) -> dict[int, object]:  # noqa: ANN001 — a Document
        """The bank tiles ``changed`` canvas slots edited, as ``{index: tile}``.

        The inverse of what the renderer did to get those slots on screen, undone
        in the order it was applied: a slot names a cell and one of its tiles
        (:meth:`~...selection.SelectionMixin._bank_tile_at_slot`), the cell's
        **flips** mirrored that tile, and its **palette row** was folded into the
        indices. So both come off here — a stroke drawn on a mirrored cell has to
        be stored the way the file holds the tile, or the mirror bakes itself in
        and the art comes apart the moment the same tile is drawn unflipped
        somewhere else. This is the tilemap's twin of the ``unapply_orientation``
        a rearranged view does (:meth:`~...tile_bytes.TileBytesMixin._actual_runs`).

        A dict rather than a run, because a map's slots are not its file's tiles:
        the picture is a **many-to-one** scatter of the bank, so one gesture can
        reach the same tile from several cells and cannot reach a contiguous span
        of anything. Where it does, **the last slot wins** — which is also what the
        user sees, since every cell drawing that tile repaints together
        (``docs/design/tilemap-entry.md`` §8.2).

        A slot that resolves to nothing is dropped: past the last cell, or a cell
        pointing outside the bank, which draws blank and has no bytes to write.
        """
        edits: dict[int, object] = {}
        cells = doc.laid_out_cells  # hoisted: it builds a list on an assembly
        space = self._index_space()
        folds = self._folds_palette_rows()
        tables: dict[int, bytes] = {}  # one per destination row, not per cell
        for slot in changed:
            found = self._bank_tile_at_slot(slot, cells)
            if found is None:
                continue
            cell, index = found
            tile = unapply_orientation(tiles[slot], cell_orientation(cell))
            # Direct colour has no indices for a row to live in, so there is
            # nothing folded in to take back out (the guard `expand_cells` applies
            # going the other way).
            #
            # Resolved into the destination cell's row **by colour** rather than
            # offset by it: the pixels reaching here were painted through that
            # cell for a stroke, but **moved in from another** for a float, a
            # paste or a marquee flip spanning two rows. Subtracting the
            # destination's base goes negative for those and clamps to zero,
            # blanking every pixel whose colour sat below it; a remainder keeps
            # the offset instead, which hands a grey composed off one row to
            # whatever the destination row holds at that offset — the colours
            # come out unrelated. Matching the colour answers both: a painted
            # pixel is already on its own row and recovers its own index exactly
            # (:meth:`~...palette_regions.PaletteRegionsMixin._row_fold_table`).
            if folds and tile.bytes_per_pixel == 1:
                base = self._cell_paint_base(cell, space)
                table = tables.get(base)
                if table is None:
                    table = tables[base] = self._row_fold_table(base, space)
                tile = tile.remapped(table)
            edits[index] = tile
        return edits

    # -- gesture dispatch --------------------------------------------------
    def _on_pixel_pressed(self, x: int, y: int, button) -> None:
        if self._doc is None:
            return
        spec = SPEC_BY_TOOL[self._tool]
        # Right-click is the eyedropper on every tool, as tile editors do.
        if button == Qt.MouseButton.RightButton or spec.gesture is Gesture.SAMPLE:
            self._eyedrop_at(x, y)
            return
        if button != Qt.MouseButton.LeftButton:
            return
        if not self._pixel_edit_available():
            # What a map paints into can go while the mode stays armed — a table
            # it draws through failing to open under it, with nothing re-reading
            # the map — and a stroke with nowhere to land would still cost an
            # undo step (``_commit_grid``'s ``no_op_step``). The mode is put
            # down instead, as a re-read would have put it down.
            self._drop_unavailable_edit_mode()
            return
        # A new press is a new gesture: whatever the last one left flagged is
        # over, and must not be reverted by the pushes this press makes.
        self._marquee_gesture = False
        if spec.gesture is not Gesture.MARQUEE:
            # Painting under a live float would paint *beneath* pixels that are
            # still in the air, against a base captured before the stroke — so a
            # paint/fill gesture lands the float first, keeping the selection it
            # is about to paint through.
            self._commit_float(keep_selection=True)
        if spec.gesture is Gesture.FILL:
            self._fill_at(x, y)
        elif spec.gesture is Gesture.REPLACE:
            self._replace_at(x, y)
        elif spec.gesture is Gesture.MARQUEE:
            self._marquee_press(x, y)
        else:  # FREEHAND / SHAPE
            self._begin_stroke(x, y)

    def _on_pixel_moved(self, x: int, y: int) -> None:
        if self._stroke_active:
            self._paint_stroke(x, y)
        elif self._marquee is not None or self._float_grid is not None:
            self._marquee_drag(x, y)

    def _on_pixel_released(self, x: int, y: int) -> None:
        if self._stroke_active:
            self._end_stroke(x, y)
        elif self._marquee is not None or self._float_grid is not None:
            self._marquee_release(x, y)

    # -- strokes (pencil / line / rect / ellipse) -------------------------
    def _begin_stroke(self, x: int, y: int) -> None:
        grid = self._window_grid()
        if grid is None:
            return
        self._stroke_base_grid = grid
        self._stroke_grid = grid.copy()
        self._stroke_anchor = (x, y)
        self._stroke_last = (x, y)
        self._stroke_spec = SPEC_BY_TOOL[self._tool]
        self._stroke_active = True
        self._paint_stroke(x, y)

    def _paint_stroke(self, x: int, y: int) -> None:
        """Redraw the working grid for the current pointer and preview it.

        Freehand paints along the segment from the last sample (so a fast stroke
        has no gaps); a shape tool recomputes from the anchor over a clean copy of
        the base, so dragging replaces the rubber-banded shape rather than piling
        shapes up.
        """
        spec = self._stroke_spec
        assert spec is not None and spec.rasterize is not None
        if spec.gesture is Gesture.FREEHAND:
            lx, ly = self._stroke_last
            self._paint_pixels(self._stroke_grid, spec.rasterize(lx, ly, x, y))
        else:
            self._stroke_grid = self._stroke_base_grid.copy()
            ax, ay = self._stroke_anchor
            self._paint_pixels(self._stroke_grid, spec.rasterize(ax, ay, x, y))
        self._stroke_last = (x, y)
        self._render_preview(self._stroke_grid)

    def _end_stroke(self, x: int, y: int) -> None:
        self._paint_stroke(x, y)
        grid, base = self._stroke_grid, self._stroke_base_grid
        text = f"draw {self._stroke_spec.label.lower()}"
        self._clear_stroke()
        self._commit_grid(grid, base, text)

    def _clear_stroke(self) -> None:
        self._stroke_active = False
        self._stroke_spec = None
        self._stroke_grid = self._stroke_base_grid = None

    # -- fill & eyedropper -------------------------------------------------
    def _fill_at(self, x: int, y: int) -> None:
        """Flood the region under ``(x, y)``, confined to the selection if any."""
        base = self._window_grid()
        if base is None:
            return
        grid = base.copy()
        mask = self._marquee
        bounds = None
        if mask is not None:
            bounds = (mask.x(), mask.y(), mask.right(), mask.bottom())
        self._paint_pixels(grid, draw.flood_fill(grid, x, y, bounds))
        if self._commit_grid(grid, base, "fill"):
            self.statusBar().showMessage("Filled a region.")

    def _replace_at(self, x: int, y: int) -> None:
        """Repaint every pixel in the view showing the colour under ``(x, y)``.

        The flood fill's whole-view twin: one click, the pen's colour, but
        reaching every pixel of the clicked colour wherever it sits rather than
        the connected region under the cursor. The pixels go through the same
        paint as a stroke (:meth:`_paint_pixels`), so a selection masks it and a
        map's palette rows fold in exactly as they do for the pen.
        """
        base = self._window_grid()
        if base is None or not (0 <= x < base.width and 0 <= y < base.height):
            return
        grid = base.copy()
        pixels = self._pixels_of_color_at(base, x, y)
        self._paint_pixels(grid, pixels)
        if self._commit_grid(grid, base, "replace color"):
            self.statusBar().showMessage(
                f"Replaced {counted(len(pixels), 'pixel')} of the clicked color."
            )

    def _pixels_of_color_at(self, grid, x: int, y: int) -> list[tuple[int, int]]:  # noqa: ANN001 — a grid
        """Every pixel of ``grid`` drawn in the colour at ``(x, y)``.

        **Colour, not stored index.** A pixel's colour is its index *and the
        row it is drawn through*: two tiles storing index 3 show different
        colours when one sits in a region pinned to another row, and the user
        clicked a colour. So where pixels of the view can be drawn through
        different rows, the row is part of the match. A map that folds rows into
        its indices has already answered — its composed indices are absolute,
        so equal values are equal colours — and so has a direct-colour view,
        whose values are the colours. Only a pixel document with pinned regions
        needs the row looked up, and it is constant across a tile, so it is
        asked once per tile (:meth:`~...palette_regions.PaletteRegionsMixin.
        _pinned_palette_base`).
        """
        target = grid.get(x, y)
        w = grid.width
        if grid.bytes_per_pixel == 1:
            # The index grid is one byte per pixel, so its buffer is the pixels.
            matches = [
                divmod(i, w)[::-1] for i, v in enumerate(grid.data) if v == target
            ]
        else:
            matches = [
                (px, py)
                for py in range(grid.height)
                for px in range(w)
                if grid.get(px, py) == target
            ]
        if (
            self._is_direct_color()
            or self._folds_palette_rows()
            or self._active_palette_regions().is_empty()
        ):
            return matches
        tile_w, tile_h = self._pixel_tile_size()
        bases: dict[tuple[int, int], int] = {}

        def row_at(px: int, py: int) -> int:
            at = (px // tile_w, py // tile_h)
            base = bases.get(at)
            if base is None:
                base = bases[at] = self._pinned_palette_base(
                    at[0] * tile_w, at[1] * tile_h
                )
            return base

        wanted = row_at(x, y)
        return [(px, py) for px, py in matches if row_at(px, py) == wanted]

    def _sampled_value(self, x: int, y: int) -> int | None:
        """What the pixel at canvas ``(x, y)`` shows — the eyedropper's read.

        On a **tilemap** this resolves the one tile under the cursor instead of
        composing the picture to read a single pixel out of it: a right-click is
        the one gesture that wants no image at all, and a map's is the whole file
        rather than a view window, so composing it costs the same as a repaint.
        The tile comes from the same cached bank the renderer draws from
        (:func:`~celpix.pipeline.pipeline.tile_bank`), so an unsaved edit is
        already in it.

        What is read back has to be what was *drawn*, so the owner's two
        contributions go on rather than coming off (the direction
        :meth:`_bank_tiles_from` runs): the coordinate is mirrored into the stored
        tile — which :meth:`~...selection.SelectionMixin._bank_pixel_at` has
        already done — and the palette row is added to the index. Composing and
        sampling would apply both by construction; doing it by hand is only worth
        it because this is the one read that wants a pixel rather than a picture.

        One lookup for both shapes, so the sample and the pen name the same piece
        on an object as they do on a grid map. Falls back to composing where it
        has no answer: a cell or a piece pointing outside the bank draws blank,
        and a pixel document has no owners at all.
        """
        doc = self._doc
        mapped = doc is not None and doc.is_tilemap
        found = self._bank_pixel_at(x, y) if mapped else None
        if found is not None:
            owner, index, tx, ty = found
            bank = pipeline.tile_bank(doc, self._registry)
            if 0 <= index < len(bank):
                tile = bank[index]
                value = tile.get(tx, ty)
                # Direct colour carries no indices for a row to shift, the guard
                # `expand_cells` applies on the way out.
                if tile.bytes_per_pixel == 1:
                    value += self._cell_paint_base(owner)
                return value
        grid = self._window_grid()
        if grid is None or not (0 <= x < grid.width and 0 <= y < grid.height):
            return None
        return grid.get(x, y)

    def _eyedrop_at(self, x: int, y: int) -> None:
        value = self._sampled_value(x, y)
        if value is None:
            return
        # A pixel of a tilemap belongs to a tile as much as to a colour, and the
        # two panels answer one question each: the tile sheet picks the tile it
        # was drawn from, the palette grid the colour - and, with it, the
        # palette row that colour sits in, which on a map whose cells carry
        # rows is the row the cell is drawn through
        # (:meth:`~...palette_regions.PaletteRegionsMixin._cell_paint_base` folded
        # it into the value, and ``select_index`` reads it back out).
        self._point_source_at_pixel(x, y)
        if self._is_direct_color():
            self._pen_argb = value
            self.statusBar().showMessage(f"Picked color {format_argb(value)}.")
        else:
            # Against the row the pixel is *shown* through, which inside a pinned
            # palette region is not the view's own (see _pinned_palette_base).
            # Sampling has to name the colour under the cursor, or picking inside a
            # pinned region would hand back a colour that is nowhere on screen.
            #
            # **Nothing to add where the row is already in the value.** On a map
            # whose cells carry rows, :meth:`_sampled_value` has folded the cell's
            # row in — that is what makes it equal the composed picture — and
            # `_pinned_palette_base` answers with that same row, so adding it here
            # counted it twice: the swatch two rows further on, Palette Row dragged to
            # double the cell's row, and, once the palette is only as long as the
            # file needs, an index off the end that selects nothing and leaves the
            # pen at 0. Zero on every other document, where `_cell_paint_base` is
            # itself zero and this base is the only one applied.
            base = 0 if self._folds_palette_rows() else self._pinned_palette_base(x, y)
            # select_index moves the active palette row to the entry it selects, so
            # picking inside a pinned region also makes that row the drawing row —
            # which keeps the pen's stored index (selected - base) equal to the
            # value that was picked.
            self._palette_panel.select_index(base + value)
            self.statusBar().showMessage(f"Picked color index {value}.")
        # The direct-colour branch sets the pen behind the palette panel's back,
        # so the preview is re-armed here rather than off its selection signal.
        self._sync_paint_preview()

    # -- marquee & floating selection --------------------------------------
    def _marquee_press(self, x: int, y: int) -> None:
        """Press with the Select tool: take hold of the selection, else start one.

        Pressing inside the selection picks its pixels up — lifting them into a
        floating selection the first time, then grabbing that same float on every
        later press — so a selection can be nudged as often as the user likes
        before it comes down. Pressing anywhere else **lands** a live float over
        whatever it hovers on and anchors a fresh rectangle the drag grows.
        """
        self._marquee_gesture = False  # set once the press has done its pushing
        # The selection as it stood before this gesture — what an undo of the
        # resulting step puts back (see _marquee_release).
        self._marquee_before = None if self._marquee is None else QRect(self._marquee)
        if self._marquee is not None and self._marquee.contains(x, y):
            self._lifted_on_press = self._float_grid is None
            if self._lifted_on_press:
                self._lift_float(cut=True)
            if self._float_grid is not None:
                fx, fy = self._float_pos
                self._float_offset = (x - fx, y - fy)
            self._marquee_gesture = True
            return
        self._lifted_on_press = False
        self._commit_float()  # pressing away from the pixels sets them down
        # Landing those pixels was a step of its own, and it dropped the selection
        # with them — so what this gesture began with is what is left after it,
        # not the rectangle that was on the float (see _marquee_release).
        self._marquee_before = self._marquee
        self._marquee_anchor = (x, y)
        self._marquee = QRect(x, y, 1, 1)
        self._canvas.set_marquee(self._marquee)
        self._marquee_gesture = True

    def _on_pixel_double_clicked(self, x: int, y: int) -> None:
        """Double-click with Select: take the whole tile the pixel sits in.

        The press that opened the double-click already began a gesture — a fresh
        1x1 marquee, or a grab on the selection's pixels. A float that press
        *lifted* is discarded, since the double-click supersedes it and a lift
        has written nothing; one that was already in the air is a selection of
        its own, so it comes down where it hovers first. ``_marquee_before``
        still holds the selection as it stood before that press, so the
        re-selection lands as the one undo step a single interaction should.
        """
        if self._doc is None or SPEC_BY_TOOL[self._tool].gesture is not Gesture.MARQUEE:
            return
        # Found before anything is dropped: with no tile to take, the press's
        # gesture is simply undone, rather than leaving a selection dropped (or
        # a float landed) with nothing recorded for it.
        grid = self._window_grid()
        tile_w, tile_h = self._doc.tile_width, self._doc.tile_height
        # Tiles are composed into the window on tile-sized cells whatever the
        # arrangement, so the cell is a plain floor-divide — and clipping keeps a
        # partial tile at the window's edge inside the image.
        rect = (
            None
            if grid is None
            else QRect(
                (x // tile_w) * tile_w, (y // tile_h) * tile_h, tile_w, tile_h
            ).intersected(QRect(0, 0, grid.width, grid.height))
        )
        if rect is None or rect.isEmpty():
            self._revert_marquee_gesture()
            return
        # The double-click replaces the press's gesture; the canvas has already
        # ended the drag, so no release will come to close it.
        self._marquee_gesture = False
        if self._lifted_on_press:
            self._clear_pixel_selection()  # also drops the press's marquee
            self._refresh_view()  # repaint over the blanked-source preview
        else:
            self._commit_float()
            self._marquee_before = self._marquee  # that landing was its own step
        before = self._marquee_before
        self._marquee = rect
        self._marquee_anchor = (rect.x(), rect.y())
        self._canvas.set_marquee(rect)
        if before != rect:
            self._push_pixel_interaction(before, rect, "select tile")
        self._after_pixel_change()
        self.statusBar().showMessage(f"Selected the {tile_w}×{tile_h} tile.")

    def _marquee_drag(self, x: int, y: int) -> None:
        if self._float_grid is not None:
            ox, oy = self._float_offset
            self._float_pos = (x - ox, y - oy)
            self._sync_float_marquee()
            self._show_float()
            return
        if self._marquee is None:
            return
        ax, ay = self._marquee_anchor
        if QApplication.keyboardModifiers() & Qt.KeyboardModifier.ShiftModifier:
            x, y = self._square_corner(ax, ay, x, y)
        self._marquee = QRect(min(ax, x), min(ay, y), abs(x - ax) + 1, abs(y - ay) + 1)
        self._canvas.set_marquee(self._marquee)

    def _paint_window_size(self) -> tuple[int, int]:
        """How big the paintable picture is, in pixels — the bound both a square
        marquee and a centred paste clamp to.

        Not ``Cols x Rows`` for a **tilemap**. There Cols counts *cells* rather
        than tiles, so a map of metatiles would come out half its real width, and
        Rows means nothing at all — a tilemap has no view window and is always
        drawn entire (``docs/design/tilemap-entry.md`` §8), so a 512-pixel-tall
        screen would clamp to whatever rows the spin happened to
        hold. Derived rather than composed, since a Shift-drag asks this on every
        mouse move and composing a map is the whole file.
        """
        doc = self._doc
        if doc is None:
            return (0, 0)
        grid = self._grid_tilemap()
        if grid is None:
            return (
                self._columns.value() * doc.tile_width,
                self._view_rows() * doc.tile_height,
            )
        across, down = grid.cell_tiles
        cols = max(1, grid.drawn_columns or self._tilemap_columns())
        rows = ceil_div(len(grid.laid_out_cells), cols)
        return (cols * across * doc.tile_width, rows * down * doc.tile_height)

    def _square_corner(self, ax: int, ay: int, x: int, y: int) -> tuple[int, int]:
        """Snap the drag corner ``(x, y)`` so the marquee is square (Shift held).

        The side is the larger of the two drag extents, kept in the drag's
        direction from the anchor, then clamped so the square can't run off the
        window on either axis — a square that wouldn't fit shrinks to what does.
        """
        dx, dy = x - ax, y - ay
        side = max(abs(dx), abs(dy))
        if self._doc is not None:
            win_w, win_h = self._paint_window_size()
            room_x = (win_w - 1 - ax) if dx >= 0 else ax
            room_y = (win_h - 1 - ay) if dy >= 0 else ay
            side = min(side, room_x, room_y)
        return ax + (side if dx >= 0 else -side), ay + (side if dy >= 0 else -side)

    def _marquee_release(self, x: int, y: int) -> None:
        """End a marquee gesture: park a moved float, or treat a bare click as
        deselect.

        A **move** sets nothing down here (see :meth:`_park_float`): the pixels
        stay in the air with the selection on them, so they can be dragged on and
        on — each drag its own undo step — until the selection is cleared or
        replaced. Releasing without having dragged leaves everything as it was.

        A bare *click* elsewhere — press and release on the same pixel, so the
        anchor rect never grew past 1×1 — deselects instead. A one-pixel selection
        is of no use, and clicking off a selection to drop it is what the gesture
        reads as.

        A click *inside* the selection that never dragged puts back the float its
        press lifted: nothing moved, so there is no step to record, and pixels
        left in the air with no step behind them would outlive an undo of the
        edit they were lifted from — landing them later would write that edit
        back.
        """
        self._marquee_gesture = False
        if self._float_grid is not None:
            if self._lifted_on_press and self._float_rect() == self._marquee_before:
                self._revert_marquee_gesture()
                return
            self._park_float()
            self._after_pixel_change()
            return
        before = self._marquee_before
        if (
            self._marquee is not None
            and self._marquee.width() == 1
            and self._marquee.height() == 1
        ):
            self._clear_pixel_selection()  # drops the marquee and its canvas overlay
        # Making, replacing or dropping a selection is an interaction of its own —
        # but a click that left the selection exactly as it was is not.
        if before != self._marquee:
            self._push_pixel_interaction(before, self._marquee, "select pixels")
        self._after_pixel_change()

    def _park_float(self) -> None:
        """Park a dragged float: the pixels stay in the air, the selection on them.

        Releasing the mouse writes **nothing**. A move's source is *shown* blank
        from the first drag onward, so the pixels read as picked up rather than
        copied — but that hole is only owed, not written, and it stays at the
        rectangle they were first lifted from however far they travel afterwards.
        Both halves are settled at once when the pixels come down (see
        :meth:`_commit_float`), which is what dropping or replacing the selection
        does.

        The drag is still one interaction, so the selection travelling with the
        pixels takes one undo step — and because nothing has been written, undoing
        it simply takes the float back out of the air, revealing the pixels
        untouched where they came from.
        """
        assert self._float_grid is not None
        before, after = self._marquee_before, self._float_rect()
        self._sync_float_marquee()
        if before == after:
            return
        state = FloatState(self._float_grid, self._float_source_rect)
        self._push_pixel_interaction(
            before,
            after,
            "move selection",
            # The press either lifted this float (so before it there was only a
            # marquee) or grabbed one already up, which undo has to put back.
            before_float=None if self._lifted_on_press else state,
            after_float=state,
        )

    def _revert_marquee_gesture(self) -> None:
        """Put the selection back as the Select press found it.

        Writes nothing and pushes nothing, which is safe because the press
        recorded nothing either (a float it landed was its own step, taken before
        the gesture began). A float the press *lifted* goes back down — lifting
        wrote nothing — one it grabbed returns to where it hovered, and a
        rectangle being drawn gives way to the selection it was replacing.
        """
        self._marquee_gesture = False
        before = self._marquee_before
        if self._float_grid is not None and not self._lifted_on_press:
            if before is not None:
                self._float_pos = (before.x(), before.y())
            self._sync_float_marquee()
            self._show_float()
        else:
            lifted = self._float_grid is not None
            self._clear_pixel_selection()
            self._marquee = None if before is None else QRect(before)
            self._canvas.set_marquee(self._marquee)
            if lifted and self._doc is not None:
                self._refresh_view()  # take the hole the lift was showing away
        self._after_pixel_change()

    def _settle_marquee_gesture(self) -> None:
        """End a Select drag now, as its release would have.

        For the keys that act on the selection while the button is still down
        (Esc, a transform, a clipboard edit): they need the drag's result on the
        stack before their own step, and the release that follows must then find
        nothing left to record — or it pushes a second step from a stale before.
        """
        if not self._marquee_gesture:
            return
        self._canvas.cancel_drag()
        self._marquee_release(*self._marquee_anchor)

    def _abort_live_gestures(self) -> None:
        """Abandon any drag in progress, writing and pushing nothing.

        A drag previews on live state — a stroke over a grid composed at the
        press, a stamp stroke in the document's own cells, a float carried by
        the pointer — and records once, on release, against the window as it
        stands *then*. Anything that moves the window under a held button would
        have that release commit onto the wrong entry or offset, write the
        preview into another document, or paint back over what an undo just
        took away. So before every command apply (``_undo_apply``) and every
        entry switch the drag is taken back to what its press found, and the
        canvas forgets the button: the pointer's next move paints nothing and
        its release records nothing.

        A gesture's own commit never trips this — each clears its live state
        before it pushes.
        """
        stroke = self._stroke_active
        stamp = self._abort_stamp_stroke()
        pieces = self._abort_subsprite_drag()
        marquee = self._marquee_gesture
        if not (stroke or stamp or pieces or marquee):
            return
        self._canvas.cancel_drag()
        self._clear_stroke()
        if marquee:
            self._revert_marquee_gesture()
        if (stroke or stamp) and self._doc is not None:
            self._refresh_view()  # take the uncommitted preview off the canvas

    def _lift_float(self, cut: bool) -> None:
        """Lift the marquee's pixels into a floating selection.

        Nothing is written here, on the drop, or anywhere in between — the whole
        move becomes one undoable edit when the pixels land. When ``cut`` the
        source is *shown* blank for as long as they are in the air (and blanked
        for real when they come down); a non-cut lift leaves it alone.
        """
        if self._doc is None or self._marquee is None:
            return
        base = self._window_grid()
        if base is None:
            return
        rect = self._marquee
        self._float_grid = draw.extract_region(
            base, rect.x(), rect.y(), rect.width(), rect.height()
        )
        self._float_pos = (rect.x(), rect.y())
        # Copied: the hole outlives the marquee it was lifted from, and rides the
        # undo stack in a FloatState.
        self._float_source_rect = QRect(rect) if cut else None
        self._sync_float_marquee()
        self._refresh_float_preview(base)
        self._show_float()
        self._after_pixel_change()

    def _commit_float(self, *, keep_selection: bool = False) -> None:
        """Set a floating selection down: its pixels overwrite what they hover on.

        Composites the float onto the window **as it stands now** — blanking a
        move's source for real on the way, so the whole move is one undoable edit
        — and drops the selection with it. A no-op when no float is live, so every
        "the selection is going away" path (Esc, a click elsewhere, a drawing
        gesture, leaving pixel mode, a write) can call it freely.

        ``keep_selection`` leaves the marquee on the pixels where they landed, for
        the caller that isn't deselecting at all: a drawing gesture has to set the
        float down before it can paint, but the selection it paints through must
        survive that (see :meth:`_paint_pixels`).
        """
        if self._float_grid is None:
            return
        float_grid = self._float_grid
        fx, fy = self._float_pos
        source = self._float_source_rect
        moved = source is not None
        landed = self._float_rect()
        state = FloatState(float_grid, source)
        base = self._window_grid()
        self._clear_pixel_selection()
        if keep_selection:
            self._marquee = landed
            self._canvas.set_marquee(landed)
        if base is None:
            return
        text = "move pixels" if moved else "paste pixels"
        dest = base.copy()
        if source is not None:
            self._clear_rect(dest, source)
        draw.blit_region(dest, float_grid, fx, fy)
        with self._float_leaves_the_air(
            text, state, was=landed, becomes=landed if keep_selection else None
        ):
            # Landing a float is a selection gesture, not a paint: if it never left
            # home there is nothing to record, so no empty step.
            self._commit_grid(dest, base, text, no_op_step=False)

    def _discard_float(self, text: str) -> None:
        """Take the floating pixels out of the air without setting them down.

        What a move already lifted stays gone — the hole it owed is written here —
        so cutting or clearing a float means "these pixels are deleted", not "put
        them back". A paste owes no hole, so discarding one writes nothing.
        """
        if self._float_grid is None:
            return
        source = self._float_source_rect
        state = FloatState(self._float_grid, source)
        was = self._float_rect()
        base = self._window_grid()
        self._clear_pixel_selection()
        with self._float_leaves_the_air(text, state, was=was, becomes=None):
            if source is None or base is None:
                if self._doc is not None:
                    self._refresh_view()  # take the float's overlay off the canvas
                return
            dest = base.copy()
            self._clear_rect(dest, source)
            self._commit_grid(dest, base, text, no_op_step=False)

    @contextmanager
    def _float_leaves_the_air(
        self,
        text: str,
        state: FloatState | None,
        *,
        was: QRect | None,
        becomes: QRect | None,
    ):
        """Group the bytes a float writes on its way down with the float itself.

        Pixels in the air are display state, so the write is only half of what
        taking them out of the air did: the other half is the float, and undo has
        to put that back too. Without it the bytes revert underneath a *landed*
        selection — pixels sitting at the destination they were dragged to, but
        now really there and owing no hole — so moving them again would blank the
        destination instead of the place they came from.

        Both halves go on the stack as one macro, the float state pushed first so
        undo restores the bytes and *then* lifts the pixels back over them. A
        ``None`` state is a plain marquee going with the pixels it erased (Cut,
        Clear): undo then hands the selection back along with them. A no-op
        while a command is applying (nothing may push from there) and with no
        current entry, where an empty macro is all it could leave behind.
        """
        if self._applying_undo or self._workspace.current is None:
            yield
            return
        self._undo_stack.beginMacro(text)
        try:
            self._push_pixel_interaction(was, becomes, text, before_float=state)
            yield
        finally:
            self._undo_stack.endMacro()

    def _float_rect(self) -> QRect | None:
        """Where the floating pixels are, or None with nothing in the air."""
        if self._float_grid is None:
            return None
        fx, fy = self._float_pos
        return QRect(fx, fy, self._float_grid.width, self._float_grid.height)

    def _sync_float_marquee(self) -> None:
        """Keep the selection on the floating pixels.

        A float *is* the selection while it is up — the clipboard, the transforms
        and the next press all read it through ``_marquee`` — so the rectangle
        travels with the pixels instead of staying where they were lifted from.
        The canvas draws the float's own outline, so it needs no marquee over it.
        """
        self._marquee = self._float_rect()
        self._canvas.set_marquee(None)

    def _refresh_float_preview(self, base=None) -> None:  # noqa: ANN001 — a grid
        """Show the hole a lifted float owes, over the base image as it stands.

        A move's source is only *shown* blank while the pixels are in the air, so
        every repaint of the base — a scroll, a palette edit, an undo elsewhere —
        has to punch it back in. A no-op when nothing is up or the float is a
        paste, which removed nothing.
        """
        if self._float_source_rect is None or self._doc is None:
            return
        if base is None:
            base = self._window_grid()
            if base is None:
                return
        preview = base.copy()
        self._clear_rect(preview, self._float_source_rect)
        self._render_preview(preview)

    def _clear_selection_on_background(self) -> None:
        """A click on the canvas surround (off the art) drops the pixel selection.

        Clicking past the edge of the image is the same gesture as clicking away
        from a selection inside it, so it reads as a deselect. A live float comes
        down first — "click away to drop" — and a click with nothing selected
        records nothing.
        """
        if self._edit_mode is not EditMode.PIXEL or self._doc is None:
            return
        if self._float_grid is not None:
            self._commit_float()
            self._after_pixel_change()
            return
        before = self._marquee
        if before is None:
            return
        self._clear_pixel_selection()  # drops the marquee and its canvas overlay
        self._push_pixel_interaction(before, None, "clear selection")
        self._after_pixel_change()

    def _apply_marquee(
        self, rect: QRect | None, float_state: FloatState | None = None
    ) -> None:
        """Restore a pixel selection from the undo stack — no commit either way.

        A selection that was **in the air** comes back floating, with the hole its
        move still owed: a float writes nothing until it lands, so restoring one is
        pure display state and the pixels it shows are still in the document where
        they were lifted from. Either end of a float transition repaints the base,
        which is what puts that blanked source on screen or takes it off again.
        """
        had_float = self._float_grid is not None
        self._clear_pixel_selection()
        self._marquee = None if rect is None else QRect(rect)
        if float_state is not None and rect is not None:
            self._float_grid = float_state.grid
            self._float_pos = (rect.x(), rect.y())
            self._float_source_rect = float_state.source
        self._canvas.set_marquee(
            None if self._float_grid is not None else self._marquee
        )
        if (had_float or self._float_grid is not None) and self._doc is not None:
            self._refresh_view()  # re-renders the base, hole preview included
        self._show_float()
        self._after_pixel_change()

    def _push_pixel_interaction(
        self,
        before: QRect | None,
        after: QRect | None,
        text: str,
        *,
        before_float: FloatState | None = None,
        after_float: FloatState | None = None,
    ) -> None:
        """Record a pixel interaction that rewrote no bytes as its own undo step.

        Covers a selection made/replaced/moved/dropped and a painting gesture that
        changed nothing, so every interaction costs one step either way. The float
        states say which ends of the transition had pixels in the air.
        """
        entry = self._workspace.current
        if entry is None or self._applying_undo:
            return
        self._undo_stack.push(
            PixelSelectionCommand(
                self,
                entry,
                text,
                before=before,
                after=after,
                before_float=before_float,
                after_float=after_float,
            )
        )

    def _clear_pixel_selection(self) -> None:
        """Drop the pixel selection, and any float in the air with it.

        Nothing is written: a float that is dropped rather than landed changed
        nothing, so the document still holds exactly what it was lifted from.
        """
        self._float_grid = None
        self._float_source_rect = None
        self._canvas.set_float(None)
        self._marquee = None
        self._canvas.set_marquee(None)

    def _after_pixel_change(self) -> None:
        """Reconverge the actions gated on a pixel selection (clipboard/transform)."""
        self._sync_edit_actions()
        self._sync_transform_actions()

    # -- pixel clipboard (Cut / Copy / Paste / Clear / Select All) ---------
    def _selected_region(self):
        """The selected pixels themselves: the float when one is in the air, else
        what the marquee covers in the window."""
        if self._float_grid is not None:
            return self._float_grid
        rect, base = self._marquee, self._window_grid()
        if rect is None or base is None:
            return None
        return draw.extract_region(
            base, rect.x(), rect.y(), rect.width(), rect.height()
        )

    def _pixel_copy(self) -> None:
        if self._doc is None or self._marquee is None:
            self.statusBar().showMessage("Select a pixel rectangle to copy.")
            return
        region = self._selected_region()
        if region is None:
            return
        self._put_pixel_clipboard(region)
        self.statusBar().showMessage(f"Copied {region.width}×{region.height} pixels.")

    def _blank_marquee(self, rect: QRect, text: str, done: str) -> None:
        """Erase ``rect`` from the view - the tail Cut and Clear share.

        Floating pixels are already off the page, so erasing them is just never
        setting them down; otherwise the hole is punched into the window grid and
        committed as one undoable edit under ``text``. ``done`` is the status line
        on success, which is why the two gestures word it themselves.
        """
        if self._float_grid is not None:
            self._discard_float(text)
            self.statusBar().showMessage(done)
            return
        base = self._window_grid()
        if base is None:
            return
        grid = base.copy()
        self._clear_rect(grid, rect)
        # The selection goes with the pixels, and is half of the step: undo puts
        # the rectangle back over them. The macro is the step even when the
        # region was already blank, so the commit adds no empty one of its own.
        with self._float_leaves_the_air(text, None, was=rect, becomes=None):
            self._clear_pixel_selection()
            written = self._commit_grid(grid, base, text, no_op_step=False)
        if written:
            self.statusBar().showMessage(done)

    def _pixel_cut(self) -> None:
        self._settle_marquee_gesture()
        rect = self._marquee
        if self._doc is None or rect is None:
            return
        region = self._selected_region()
        if region is None:
            return
        self._put_pixel_clipboard(region)
        size = f"{region.width}×{region.height}"
        self._blank_marquee(rect, "cut pixels", f"Cut {size} pixels.")

    def _pixel_clear(self) -> None:
        self._settle_marquee_gesture()
        rect = self._marquee
        if self._doc is None or rect is None:
            return
        size = f"{rect.width()}×{rect.height()}"
        self._blank_marquee(rect, "clear pixels", f"Cleared {size} pixels.")

    def _pixel_paste(self) -> None:
        """Drop the clipboard in as a floating selection, centred on the view.

        A paste arrives **in the air**: it hides what is under it but writes
        nothing, so it can be dragged into place — and thrown away again — before
        it lands, which is what clearing or replacing the selection does. It comes
        in centred on what is on screen rather than at the origin, so it arrives
        where the user is looking however far the view is scrolled — and takes the
        Select tool with it, since a paste that can't be dragged without first
        reaching for a tool may as well have landed where it fell.
        """
        if self._doc is None:
            return
        image = clipboard.take_image()
        if image is None:
            self.statusBar().showMessage("Nothing on the clipboard to paste here.")
            return
        region, _report = self._fit_pixel_region(
            render_bridge.argb_grid_from_image(image)
        )
        self._float_region(region, "paste pixels")
        self.statusBar().showMessage(
            "Pasted as a floating selection. Drag to place; Esc sets it down."
        )

    def _float_region(
        self, region, text: str, position: tuple[int, int] | None = None
    ) -> None:  # noqa: ANN001 — an IndexGrid or ARGB grid
        """Put ``region`` in the air as a new floating selection, one undo step.

        Shared by a pixel paste and by Import from PNG on a tilemap, which is
        the same gesture with the picture coming off disk. ``position`` is the
        float's top-left; without one it arrives centred on the view.
        """
        self._settle_marquee_gesture()
        self._commit_float()  # set any live float down first (its own step)
        before = None if self._marquee is None else QRect(self._marquee)
        self._float_grid = region
        self._float_pos = position or self._centred_position(
            region.width, region.height
        )
        self._float_source_rect = None  # a paste lifted nothing, so it owes no hole
        self._sync_float_marquee()
        self._show_float()
        # Only the Select tool can pick a float up; any other would land it on the
        # first press, so arm the one the paste is asking to be dragged with.
        if SPEC_BY_TOOL[self._tool].gesture is not Gesture.MARQUEE:
            self._on_tool_selected(Tool.SELECT)
        self._push_pixel_interaction(
            before, self._marquee, text, after_float=FloatState(region)
        )
        self._after_pixel_change()

    def _centred_position(self, width: int, height: int) -> tuple[int, int]:
        """Top-left for a ``width``×``height`` region centred on the viewport.

        Clamped so it starts inside the window; a region larger than the window
        still overhangs its right/bottom edge, which is the only place it can go.
        """
        assert self._doc is not None
        cx, cy = self._viewport_centre_pixel()
        window_w, window_h = self._paint_window_size()
        return (
            max(0, min(cx - width // 2, window_w - width)),
            max(0, min(cy - height // 2, window_h - height)),
        )

    def _pixel_select_all(self) -> None:
        if self._doc is None:
            return
        self._settle_marquee_gesture()
        self._commit_float()
        grid = self._window_grid()
        if grid is None:
            return
        before = self._marquee
        self._marquee = QRect(0, 0, grid.width, grid.height)
        self._canvas.set_marquee(self._marquee)
        if before != self._marquee:  # already everything: nothing happened
            self._push_pixel_interaction(before, self._marquee, "select all pixels")
        self._after_pixel_change()

    def _put_pixel_clipboard(self, region) -> None:
        """Put a pixel region on the OS clipboard as a rendered image.

        Image-only (no tile payload — a pixel rectangle is not tile-aligned), so
        another app receives a normal picture and a paste back re-fits it to this
        view's colors; for a same-view copy the colors match exactly, so the
        round-trip is lossless. Under Transparent 0 index 0 leaves clear, as it
        is drawn, and a clear pixel is what the paste matches back onto index 0
        (:meth:`_pixel_import_target`).
        """
        assert self._doc is not None
        clipboard.put(None, self._region_image(region))

    def _fit_pixel_region(self, argb):  # noqa: ANN001, ANN202 — a grid and its fit
        """An ARGB image as a region grid fitted to this view, with its report.

        Direct-color views take the ARGB straight; indexed views quantize each
        pixel to the candidate colours (the same importer path a PNG paste uses).
        """
        if self._is_direct_color():
            return argb, QuantizeReport()
        return importer.quantize_grid(argb, self._pixel_import_target())

    def _pixel_import_target(self) -> importer.ImportTarget:
        """The colors an incoming pixel region is fitted to.

        The view's own palette row
        (:meth:`~...selection.SelectionMixin._import_target`) everywhere but a map
        whose cells carry palette rows. There the picture is composed in
        **absolute** indices spanning every row, so fitting a paste into one row
        would quantize each color off that row onto the nearest one on it — a copy
        of the map's own pixels would come back a different picture. The candidate
        set is the whole palette instead, which is the set the picture was drawn
        from; which row a pasted pixel ends up on is settled when it lands, where
        the index is reduced into the destination cell's row
        (:meth:`_bank_tiles_from`).

        Under Transparent 0 every row's index 0 is clear among them, as the
        single row is in the view's own target, so only a clear pixel reaches one.
        """
        assert self._doc is not None
        target = self._import_target()
        if not self._folds_palette_rows() or target.direct_color:
            return target
        # At least one row's worth, so a palette shorter than the format's index
        # space still yields candidates (the missing entries render as the sentinel,
        # exactly as the palette row does).
        space = self._index_space()
        count = min(256, max(len(self._doc.palette), space))
        colors = [self._doc.palette.color(i) for i in range(count)]
        if self._doc.view.transparent_zero:
            colors = clear_zeros(colors, space)
        return replace(target, colors=tuple(colors))

    def _pixel_key(self, key, shift: bool, ctrl: bool) -> bool:
        """Pixel-mode bare-key shortcuts routed from the nav event filter.

        Number keys 1–9 and 0 pick a tool; Escape commits a live float, else
        drops the marquee. Returns True when it consumed the key. Inert outside
        pixel mode or with modifiers, so tile-mode navigation is untouched.

        The tool keys are the rail's keys, so they are asked of the rail rather
        than of the mode: pixel mode can outlive the document that could be
        painted on — a map whose binding was closed under it — and a number that
        picked a tool off a greyed rail would be the mistake
        (:class:`~...navigation.KeyControl`, the same rule for the letter keys).
        """
        if self._edit_mode is not EditMode.PIXEL or shift or ctrl:
            return False
        if key == Qt.Key.Key_Escape:
            if self._marquee_gesture and self._float_grid is None:
                # Mid rubber-band: Esc cancels the rectangle being drawn.
                self._canvas.cancel_drag()
                self._revert_marquee_gesture()
                return True
            self._settle_marquee_gesture()  # a float mid-drag parks first
            if self._float_grid is not None:
                self._commit_float()
                return True
            if self._marquee is not None:
                before = self._marquee
                self._clear_pixel_selection()
                self._push_pixel_interaction(before, None, "clear selection")
                self._after_pixel_change()
                return True
            return False
        if Qt.Key.Key_0 <= key <= Qt.Key.Key_9:
            tool = TOOL_BY_KEY.get(chr(key))
            if tool is not None:
                # Swallowed either way - the rail is showing a tool set that is
                # simply not available right now, not one this key means
                # something else in.
                if self._tools_panel.isEnabled():
                    self._on_tool_selected(tool)
                return True
        return False

    # -- pixel-region transforms (the Pixel transform group) ---------------
    def _pixel_transform_source(self) -> QRect | None:
        """The pixel rectangle a flip/rotate acts on: the float, else the marquee.

        Returns a :class:`QRect` in image-pixel coordinates, or ``None`` when
        there is nothing to transform — the transform bar's enabled state reads
        this.
        """
        # Every path that puts a float in the air syncs the marquee to it, so
        # the marquee *is* the region in both cases.
        return self._marquee

    def _transform_pixel_region(self, op) -> None:
        """Flip/rotate the pixel selection — the float in place, else the marquee.

        A lifted float is transformed as a floating grid (still draggable); a bare
        marquee flips/rotates the window pixels under it and commits. Rotation is
        only offered for a square region (see the sync above), so the transformed
        region keeps its footprint.
        """
        self._settle_marquee_gesture()
        if self._float_grid is not None:
            # Still nothing written — but the float is selection state the
            # history carries, so the turn is a step of its own, or an undo past
            # it would put the pixels back in the air the wrong way round.
            was = self._float_rect()
            before = FloatState(self._float_grid, self._float_source_rect)
            self._float_grid = op.pixel_fn(self._float_grid)
            self._sync_float_marquee()  # a rotate can swap the region's sides
            self._show_float()
            self._push_pixel_interaction(
                was,
                self._float_rect(),
                f"{op.verb} selection",
                before_float=before,
                after_float=FloatState(self._float_grid, self._float_source_rect),
            )
            self.statusBar().showMessage(f"{op.past} the floating selection.")
            return
        if self._doc is None or self._marquee is None:
            return
        base = self._window_grid()
        if base is None:
            return
        grid = base.copy()
        rect = self._marquee
        region = draw.extract_region(
            grid, rect.x(), rect.y(), rect.width(), rect.height()
        )
        draw.blit_region(grid, op.pixel_fn(region), rect.x(), rect.y())
        if self._commit_grid(grid, base, f"{op.verb} pixels"):
            self.statusBar().showMessage(f"{op.past} the pixel selection.")

    def _show_float(self) -> None:
        """Render the current floating grid onto the canvas overlay (no-op if none)."""
        if self._float_grid is None or self._doc is None:
            return
        fx, fy = self._float_pos
        # Rendered exactly as the base under it was, index 0 included: a float is
        # the picture's own pixels lifted off it, and the moment the two disagree
        # about a colour the selection appears to change colour by being picked up.
        image = self._window_region_image(self._float_grid, fx, fy)
        self._canvas.set_float(image, fx, fy)

    def _region_image(self, grid):
        """A piece of the composed window, under the color rule it was drawn with.

        A float and a pixel copy are both cut out of the picture on screen, so both
        resolve back through the table that picture was rendered with
        (:meth:`~...rendering.RenderingMixin._paint_grid`, the choice the base
        was drawn through too). On a map whose cells carry palette rows the composed
        indices are **absolute** — :func:`~celpix.pipeline.pipeline.expand_cells`
        folded the row in — so offsetting them by the view's Palette Row on top of that
        renders the region however many rows further on the spin happens to sit,
        which on such a map is a row to *assign* rather than one to draw through.

        Both take the view's Transparent 0 with it. The **float** has to, or the
        pixels the base hides would come back opaque under a selection that is
        only hovering; the **clipboard** has to, because a paste under Transparent
        0 matches only a clear pixel onto index 0 (:meth:`_fit_pixel_region`), so
        an opaque index 0 would come back as some other color.
        """
        assert self._doc is not None
        return self._paint_grid(
            grid,
            pinned=self._folds_palette_rows(),
            transparent_zero=self._doc.view.transparent_zero,
        )

    def _window_region_image(self, grid, x: int, y: int):  # noqa: ANN001, ANN202 — a grid and its QImage
        """``grid`` drawn as if it sat at ``(x, y)`` in the window.

        What the stroke preview and a pixel float are drawn with, instead of
        :meth:`_region_image`: both are **stored** indices (the grid a commit
        writes), while the canvas under them was drawn with each pinned palette
        region's row folded in (:meth:`~...rendering.RenderingMixin._window_biases`).
        A pin belongs to a pixel position, so a pixel's row is decided by where
        it sits in the window, and that is what the bias map cut at ``(x, y)``
        adds back. With nothing pinned, and on a map, which folds its rows
        upstream, this is :meth:`_region_image`.
        """
        biases = self._window_bias_map() if isinstance(grid, IndexGrid) else None
        if biases is None:
            return self._region_image(grid)
        return self._paint_with_biases(
            grid,
            self._bias_crop(biases, x, y, grid.width, grid.height),
            self._doc.view.transparent_zero,
        )

    def _paint_with_biases(self, grid, biases, transparent_zero: bool):  # noqa: ANN001, ANN202 — two IndexGrids and a QImage
        """``grid`` with a same-shaped bias map added, through the pinned table.

        No saturation: rows are capped so ``row * space + index <= 255``
        (:meth:`~...palette_regions.PaletteRegionsMixin._drawn_palette_row`),
        and a sum past it raises here rather than drawing a wrong color.
        """
        shifted = IndexGrid(
            grid.width, grid.height, bytes(map(operator.add, grid.data, biases.data))
        )
        return self._paint_grid(shifted, pinned=True, transparent_zero=transparent_zero)

    def _bias_crop(self, biases, x: int, y: int, w: int, h: int):  # noqa: ANN001, ANN202 — IndexGrids
        """The ``w × h`` piece of the bias map at ``(x, y)``.

        Pixels off the window take the view row's shift, the one an unpinned
        slot gets: they are not drawn, but the sum must still be a real index.
        """
        if (x, y, w, h) == (0, 0, biases.width, biases.height):
            return biases
        out = self._view_row_biases(w, h)
        draw.copy_rect(out, 0, 0, biases, x, y, w, h)
        return out

    def _view_row_biases(self, w: int, h: int) -> IndexGrid:
        """A ``w × h`` bias map at the view row's shift, an unpinned slot's."""
        assert self._doc is not None
        fill = self._doc.view.palette_row * self._index_space()
        return IndexGrid(w, h, bytes([fill]) * (w * h))

    def _window_bias_map(self):  # noqa: ANN202 — an IndexGrid or None
        """Each window pixel's palette-row shift, or None when nothing is pinned.

        :meth:`~...rendering.RenderingMixin._window_biases` spread over the
        pixels: one tile per slot, filled with that slot's shift and composed
        through the layout :meth:`_window_grid` uses, so the map lines up with
        the window grid pixel for pixel, blocks and 2D included. Composed for
        the whole window, where the grid stops at the last tile the data
        fills: a crop from the top-left is what the shorter grid needs.

        Cached until the next refresh (:attr:`_bias_map_cache`). None on a map
        (rows fold in upstream), a sprite object and a direct-color view.
        """
        if self._bias_map_cache is None:
            self._bias_map_cache = (self._build_window_bias_map(),)
        return self._bias_map_cache[0]

    def _build_window_bias_map(self):  # noqa: ANN202 — an IndexGrid or None
        doc = self._doc
        if doc is None or doc.is_tilemap or doc.is_sprite or self._is_direct_color():
            return None
        cols, rows = self._columns.value(), self._view_rows()
        biases = self._window_biases(cols, rows)
        if biases is None:
            return None
        tw, th = doc.tile_width, doc.tile_height
        tiles = [IndexGrid(tw, th, bytes([bias]) * (tw * th)) for bias in biases]
        return pipeline.compose_tiles(tiles, self._view_layout(), rows)
